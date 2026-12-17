"""Offline publication recovery rehearsals. No Docker daemon or credentials."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_publication as release
from test_release_oci_candidate import make_candidate

REPO = "ILayZ/QBT"
VERSION = "v0.1.0"
IMAGE = "ghcr.io/ilayz/qbt-platform"
TAG = f"{IMAGE}:{VERSION}"
SOURCE = "1" * 40
LOCAL = "sha256:" + "2" * 64
REMOTE = "sha256:" + "3" * 64
OTHER = "sha256:" + "4" * 64


class FakeRelease:
    def __init__(self):
        self.release_pages = [[{"tag_name": "v0.0.9", "draft": False}], []]
        self.actual_source = SOURCE
        self.local_source = SOURCE
        self.tag_digest = None
        self.registry_error = None
        self.github_error = False
        self.remote_config = LOCAL
        self.manifest_type = "application/vnd.docker.distribution.manifest.v2+json"
        self.push_writes_tag = True
        self.on_load = None
        self.calls = []

    def run(self, args, **kwargs):
        self.calls.append(args)

        def reply(stdout="", stderr="", code=0):
            return subprocess.CompletedProcess(args, code, stdout, stderr)

        if args[:2] == ("gh", "api"):
            if self.github_error:
                return reply(stderr="authentication failed", code=1)
            if args[2] == "--paginate":
                return reply("\n".join(json.dumps([r.get("tag_name") for r in page])
                                       for page in self.release_pages))
            assert args == ("gh", "api", f"repos/{REPO}/commits/tags/{VERSION}", "--jq", ".sha")
            return reply(self.actual_source)
        if args[:2] == ("docker", "load"):
            if self.on_load:
                self.on_load()
            return reply()
        if args[:3] == ("docker", "image", "inspect"):
            return reply(json.dumps({"Id": LOCAL, "Config": {
                "Labels": {"org.opencontainers.image.revision": self.local_source},
            }}))
        if args[:4] == ("docker", "buildx", "imagetools", "inspect"):
            if self.registry_error:
                return reply(stderr=self.registry_error, code=1)
            if args[-1] == "--raw":
                assert args[4] == f"{IMAGE}@{self.tag_digest}"
                return reply(json.dumps({"schemaVersion": 2, "config": {"digest": self.remote_config}, "layers": []}))
            assert args[4] == TAG
            if self.tag_digest is None:
                return reply(stderr=f"ERROR: {TAG}: not found\n", code=1)
            return reply(json.dumps({"digest": self.tag_digest, "mediaType": self.manifest_type}))
        if args[:2] == ("skopeo", "copy"):
            assert args[2:4] == ("--preserve-digests", "--dest-authfile")
            assert args[-1] == f"docker://{TAG}"
            if self.push_writes_tag:
                self.tag_digest = self.oci_digest
            return reply()
        if args == ("docker", "push", TAG):
            if self.push_writes_tag:
                self.tag_digest = REMOTE
            return reply(f"{VERSION}: digest: {REMOTE} size: 1024\n")
        raise AssertionError(args)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.remote = FakeRelease()
        self.addCleanup(patch.stopall)
        patch("release_publication.subprocess.run", side_effect=self.remote.run).start()
        patch.dict("os.environ", {"GITHUB_REPOSITORY": REPO, "VERSION": VERSION,
                                  "GITHUB_SHA": SOURCE, "IMAGE": IMAGE}).start()

    def invoke(self, step, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["release_publication.py", step, *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    release.main()
                except SystemExit as exc:
                    return exc.code, out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def test_partial_publication_retries_without_push(self):
        code, out, _ = self.invoke("image", "--archive", "tested.tar.gz")
        self.assertEqual((code, out.strip()), (0, REMOTE))
        self.assertEqual(self.remote.tag_digest, REMOTE)
        # Simulated failure before the draft exists leaves the registry state.
        code, out, err = self.invoke("image", "--archive", "tested.tar.gz")
        self.assertEqual((code, out.strip()), (0, REMOTE))
        self.assertIn("Reusing previously published image", err)
        self.assertEqual(self.remote.calls.count(("docker", "push", TAG)), 1)
        self.assertEqual(self.invoke("verify", "--digest", REMOTE)[0], 0)

    def test_existing_draft_on_second_page_or_published_release_never_pushes(self):
        for draft in (True, False):
            with self.subTest(draft=draft):
                self.remote.release_pages[1] = [{"tag_name": VERSION, "draft": draft}]
                code, _, err = self.invoke("image", "--archive", "tested.tar.gz")
                self.assertEqual(code, 1)
                self.assertIn("release exists", err)
        self.assertTrue(all(call[:2] == ("gh", "api") for call in self.remote.calls))

    def test_differing_image_and_manifest_index_never_push(self):
        self.remote.tag_digest = REMOTE
        self.remote.remote_config = OTHER
        code, _, err = self.invoke("image", "--archive", "tested.tar.gz")
        self.assertEqual(code, 1)
        self.assertIn("different image", err)
        self.remote.remote_config = LOCAL
        self.remote.manifest_type = "application/vnd.oci.image.index.v1+json"
        code, _, err = self.invoke("image", "--archive", "tested.tar.gz")
        self.assertEqual(code, 1)
        self.assertIn("single-platform", err)
        self.assertNotIn(("docker", "push", TAG), self.remote.calls)

    def test_failed_or_ambiguous_remote_reads_never_push(self):
        self.remote.github_error = True
        self.assertEqual(self.invoke("image", "--archive", "tested.tar.gz")[0], 1)
        self.remote.github_error = False
        for error in ("ERROR: denied", "ERROR: access token not found", "ERROR: TLS timeout",
                      f"ERROR: {TAG}: not found\nretry transport failed"):
            with self.subTest(error=error):
                self.remote.registry_error = error
                self.assertEqual(self.invoke("image", "--archive", "tested.tar.gz")[0], 1)
        self.assertNotIn(("docker", "push", TAG), self.remote.calls)

    def test_moved_source_or_tag_never_continues(self):
        self.remote.actual_source = "9" * 40
        self.assertEqual(self.invoke("image", "--archive", "tested.tar.gz")[0], 1)
        self.remote.actual_source = SOURCE
        self.remote.local_source = "9" * 40
        self.assertEqual(self.invoke("image", "--archive", "tested.tar.gz")[0], 1)
        self.remote.tag_digest = OTHER
        self.assertEqual(self.invoke("verify", "--digest", REMOTE)[0], 1)
        self.assertNotIn(("docker", "push", TAG), self.remote.calls)

    def test_git_state_changed_during_archive_load_never_pushes(self):
        for state_change, reason in (
            (lambda: setattr(self.remote, "actual_source", "9" * 40), "queued source commit"),
            (lambda: self.remote.release_pages[1].append({"tag_name": VERSION, "draft": False}),
             "release exists"),
        ):
            with self.subTest(reason=reason):
                self.remote.actual_source = SOURCE
                self.remote.release_pages[1] = []
                self.remote.calls.clear()
                self.remote.on_load = state_change
                code, _, err = self.invoke("image", "--archive", "tested.tar.gz")
                self.assertEqual(code, 1)
                self.assertIn(reason, err)
                self.assertIn(("docker", "load", "--input", "tested.tar.gz"), self.remote.calls)
                self.assertNotIn(("docker", "push", TAG), self.remote.calls)
                self.assertFalse(any(call[:2] == ("docker", "buildx") for call in self.remote.calls))

    def test_successful_push_without_confirmed_readback_stops(self):
        self.remote.push_writes_tag = False
        code, out, _ = self.invoke("image", "--archive", "tested.tar.gz")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(self.remote.calls.count(("docker", "push", TAG)), 1)


    def checked_oci(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        archive = Path(directory.name) / "image.tar"
        from release_oci_candidate import file_digest

        config, expected = make_candidate(archive, source=SOURCE)
        self.remote.remote_config = config
        self.remote.oci_digest = expected
        self.remote.manifest_type = "application/vnd.oci.image.manifest.v1+json"
        return archive, file_digest(archive), expected, config, Path(directory.name) / "docker-config.json"

    def test_exact_oci_publish_and_recovery(self):
        approved = self.checked_oci()
        for _attempt in range(2):
            self.assertEqual(release.publish_approved_oci(REPO, IMAGE, VERSION, SOURCE, *approved), approved[2])
        self.assertEqual(sum(call[:2] == ("skopeo", "copy") for call in self.remote.calls), 1)
        self.assertFalse(any(call[:2] == ("docker", "push") for call in self.remote.calls))

    def test_exact_oci_never_overwrites_or_ignores_ambiguous_reads(self):
        approved = self.checked_oci()
        self.remote.tag_digest = OTHER
        with self.assertRaisesRegex(release.PublicationError, "different manifest"):
            release.publish_approved_oci(REPO, IMAGE, VERSION, SOURCE, *approved)
        self.remote.registry_error = "ERROR: access token not found"
        with self.assertRaisesRegex(release.PublicationError, "lookup failed"):
            release.publish_approved_oci(REPO, IMAGE, VERSION, SOURCE, *approved)
        self.assertFalse(any(call[:2] == ("skopeo", "copy") for call in self.remote.calls))

    def test_exact_oci_rejects_bad_receipt_or_unconfirmed_push(self):
        archive, sha, expected, config, authfile = self.checked_oci()
        with self.assertRaisesRegex(release.PublicationError, "differs from"):
            release.publish_approved_oci(REPO, IMAGE, VERSION, SOURCE, archive, "0" * 64, expected, config, authfile)
        self.assertEqual(self.remote.calls, [])
        self.remote.push_writes_tag = False
        with self.assertRaisesRegex(release.PublicationError, "lookup failed"):
            release.publish_approved_oci(REPO, IMAGE, VERSION, SOURCE, archive, sha, expected, config, authfile)



if __name__ == "__main__":
    unittest.main()
