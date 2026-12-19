# Release workflow

A version tag such as `v0.1.0` runs the Release workflow on the tagged commit.
After the builds and checks pass, the workflow pushes the Linux platform image
to GHCR and creates a **draft** GitHub Release. Creating/pushing the tag and
later publishing the draft are separate release decisions. A draft does not hide
the image: tag builds push it to the registry before the draft is created.

A tag must be SemVer (`vMAJOR.MINOR.PATCH` with an optional `-prerelease`),
its `MAJOR.MINOR.PATCH` must equal the workspace version in `Cargo.toml`, and it
must point to a commit on the default branch. The Linux binary needs glibc 2.35
or newer.

A newly created GHCR package is private; make it public in the package settings
after the first release if needed. Before any release writes, check the
publication and recovery instructions below.

## Dry run

Once this workflow is available on the default branch (or a fork's default
branch), select **Actions → Release → Run workflow** and choose the ref to test.
A manual run builds with the synthetic version `v0.0.0-rc.1`, generates a local
image SBOM, checks the assets and uploads `qbt-release-assets` to the Actions run. It does
not create a tag or draft, write to GHCR, or create attestations. Expect:

- `qbt-v0.0.0-rc.1-x86_64-unknown-linux-gnu`
- `qbt-v0.0.0-rc.1-x86_64-pc-windows-msvc.exe`
- `checksums.txt` and `platform-checksums.txt`
- `qbt-cli.cdx.json`, `qbt-engine.cdx.json`, `qbt-report.cdx.json` and
  `platform.spdx.json`

The `checksums.txt` file can be checked with `sha256sum --strict --check checksums.txt`
from the asset directory. Its commented XXH3-128 values match
`executable_xxh3_128` in manifests. Use `platform-checksums.txt` for the
separately built image binary. On a real tag run, `platform-image.txt` records
the image by immutable digest, and the workflow verifies the signed
attestations before creating the draft.

To verify a tag build after downloading its assets, use a GitHub CLI version
that includes `gh attestation verify`:

```bash
gh attestation verify qbt-v0.1.0-x86_64-unknown-linux-gnu --repo ILayZ/QBT
gh attestation verify qbt-v0.1.0-x86_64-pc-windows-msvc.exe --repo ILayZ/QBT
gh attestation verify "oci://$(cat platform-image.txt)" --repo ILayZ/QBT
```

## Partial publication and recovery

The tag workflow refuses an existing draft **or** published release before
writing anything. It resolves the Git tag explicitly, rather than a branch
with the same name. It rechecks release and tag state after loading the
tested archive, before the final registry lookup and push, and again
immediately before draft creation. Put the verified digest, source commit, binary checksums and
attestation verification in the release evidence. Consumers should pin the
`IMAGE@sha256:…` reference in `platform-image.txt`, not a mutable version tag.

1. If image publication succeeded but draft creation failed, keep the same tag
   and, for releases predating the exact-CI attempt gate below, re-run **failed
   jobs only** in the original Actions run, while the
   original image archive is retained (one day). For gated releases, retain the
   original artifact and stop for maintainer-led recovery: a publish-only retry
   cannot satisfy the current-attempt gate. Do not rebuild, retag or
   upload a replacement. The workflow compares the registry manifest's config
   digest with the ID of the tested image restored from that archive. A match
   reuses the already published digest without pushing; a mismatch, unknown
   registry state or ambiguous response stops and preserves the existing tag.
2. If a draft exists, the workflow deliberately stops. Check the original
   packed assets and verified image digest against the draft. An authorized
   maintainer may complete only missing assets without overwrite, and should
   verify every existing asset by checksum before publishing. Do not unpublish,
   edit or overwrite an already published release as a retry. If evidence is
   missing or a published artifact is wrong, stop and prepare a new version.
3. No new release writer or manual tag push may run alongside the workflow.
   The Actions concurrency group serializes this workflow per Git tag, not
   writes from outside it; GHCR tags are mutable. A successful inspect is not
   a registry lock. Do not run external writes against version tags, and never
   reinterpret an auth/network error as a missing image. On a first push or
   retry blocked by an unrecognized registry response, diagnose it rather than
   bypassing the preflight.

The offline rehearsal is
`python -m unittest discover -s scripts -p 'test_release_publication.py'`.
It models an image published before draft creation, retries against that same
immutable digest without a second push, and rejects replaced images, moved tags,
existing drafts, published releases and failed reads. It neither contacts GHCR
nor proves the live registry and new-release permission path.

## Image vulnerability and exception policy

The release maintainer owns sign-off and temporarily delegates it only to
another identified repository maintainer. Before publishing a draft, scan the
**final Linux runtime image** identified by its recorded digest with a
maintained OS-and-language vulnerability scanner. Record the scanner version,
advisory DB version/date, source commit, image digest, full findings and
decision on the release checklist. Use a DB refreshed within 24 hours of
review (or an explicitly recorded current snapshot for an offline scan).
Inventory packages from the final image, including `apt-get` packages; SPDX,
Cargo audit and `pip-audit` are useful evidence but not a substitute for an
image scan. Unavailable, stale or incomplete scans block sign-off.

Hold for any Critical or High finding unless a maintainer records a narrow
exception stating the advisory, exact affected package/version, affected image
digest, whether the path is reachable, mitigation, tracking issue, approver
and hard expiry. For a known actively exploited or remotely reachable issue
with no effective mitigation, do not approve an exception. Otherwise set
expiry at or before 30 days or the next patched release, whichever comes first;
reopen for any new image digest or advisory change. Triage other severities
with an owner and review date instead of suppressing them globally.

**Chrono**: the release maintainer owns the existing
`RUSTSEC-2026-0543` unmaintained-dependency exception in `deny.toml`, separate
from the image scan. Re-evaluate the replacement/migration and affected use
before the next release and no later than **2027-01-09**. After that date,
require a new documented maintainer decision with a tracking issue and expiry
before accepting a release. This is a manual gate; the existing cargo-deny
ignore stanza does not enforce dates. It does not waive any separate Chrono
security advisory.

For the release inventory, capture the PostgreSQL image digest from
`compose.yaml`, the target schema revision from
`apps/platform/migrations.py`, locked runtime package versions from
`apps/platform/requirements.lock`, and the tested optional clients from
`sdk/python/pyproject.toml` and `apps/mcp/requirements.lock`. Record the
checkout and the actual resolved versions used by tests that intentionally
exercise supported ranges; the lock is not evidence that every client setup
was tested.

## Measured release cost (#279)

Measured from the Release workflow runs via the Actions API (per-job
`started_at`/`completed_at`; GitHub rounds each job up to whole minutes,
minimum one minute). Neither run was on `develop`: the dry run
(2026-12-10, run 48508250611) is a `workflow_dispatch` on
`feature/270-pin-ci-and-lock-mcp` (head `a59ab87`), and the tag run
(2026-12-04, run 47338873165) is a `push` of `v0.1.0-rc.1`. The two runs
agree closely, so the figures below are stable despite the small sample.

| Job | Runner | Dry run 2026-12-10 (workflow_dispatch, attempt 1, run 48508250611) | Tag run 2026-12-04 (push, tag v0.1.0-rc.1, run 47338873165) |
| --- | --- | --- | --- |
| prepare | ubuntu-latest | 0.1 min elapsed / 1 rounded | 0.1 / 1 |
| Build Linux (`x86_64-unknown-linux-gnu`) | ubuntu-22.04 | 3.2 / 4 | 3.0 / 3 |
| Build Windows (`x86_64-pc-windows-msvc`) | windows-latest | 5.5 / 6 | 4.5 / 5 |
| Build platform image and SBOMs | ubuntu-latest | 6.4 / 7 | 6.0 / 7 |
| Verify and package release assets | ubuntu-latest | 0.1 / 1 | 0.1 / 1 |
| Attest and create draft release | ubuntu-latest | skipped (dry run) | 0.6 failed + 0.8 re-run / 2 |

Totals per run, in rounded job minutes: 13 Linux plus 6 Windows for the
dry run; 14 Linux plus 5 Windows for the tag run, including the one
re-run minute. At current list prices (Linux $0.006/min, Windows
$0.010/min) that is about **$0.13–0.14 per run** — and $0 actually
billed, because QBT is public and standard hosted runners are free.
Wall clock is about 7 minutes for both runs; the tag run's elapsed
~10 minutes includes the gap before the manual re-run of the failed
Attest job. The platform image job (~6 minutes) dominates the critical
path, with the two binary builds running in parallel with it.

Cache policy: the binaries job uses no dependency cache (release builds
must not consume caches other workflows can write); the platform job
builds the image fresh each run. Image size is not recorded by the
workflow (the GHCR package is private and the size lives only in the
build log), so it is not part of this measurement. The Dec 4 run's
attempt 1 is visible via the public API (the attempts endpoint); only
Attest failed there (36 s) and was re-run (47 s, success), so the retry
added about one rounded minute — the other jobs in attempt 2 carry
attempt 1's timestamps and were not re-run.

Decision: **do not split lanes.** At $0 billed per run the marginal
cost of the current lanes is nil, and splitting would not shorten the
wall clock — the platform job is the bottleneck and already runs in
parallel with the binary builds. Revisit only if release frequency or
job durations grow materially. This measurement does not run a live scan
or verify its cost — see the image vulnerability policy above and #321
for the offline evidence check; a real scanner/release rehearsal
remains a separate step for the release maintainer.

For a manual, offline pass over normalized evidence before sign-off, see the
[image scan evidence validator](image-scan-evidence.md). This tool does not
replace scanning or the maintainer's release review.

## Pinned inputs

Every workflow, not only Release, references actions by full 40-character
commit SHA with a trailing `# vX.Y.Z` comment, for example
`actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0`.
Dependabot (`.github/dependabot.yml`, `github-actions`) proposes SHA bumps and
updates the comment with them; review the upstream diff before merging.
`dtolnay/rust-toolchain` publishes no release tags, so it is pinned to a commit
in the history of its `master` branch, with `toolchain: stable` passed
explicitly and a `# master YYYY-MM-DD` comment giving the date the pin was
taken. Commits outside `master` history, such as the generated `stable` branch,
are eventually garbage-collected upstream
([README](https://github.com/dtolnay/rust-toolchain#choice-of-full-length-commit-sha)).
Dependabot cannot follow it, so refresh it by hand: resolve
`git ls-remote https://github.com/dtolnay/rust-toolchain refs/heads/master`,
review the upstream diff, and update the SHA and the date at every call site.
To pin a new action, resolve the tag to its commit (dereference annotated tags,
the `^{}` line of `git ls-remote --tags`) and pin that commit.

Other release inputs are pinned too:

- the Rust toolchain (`RUSTUP_TOOLCHAIN`) and `cargo-cyclonedx` by version, with
  `--locked`;
- the Dockerfile frontend (`# syntax=`) and base images by digest, and the
  platform's Python packages by the hashed `apps/platform/requirements.lock`;
- the CI PostgreSQL service by the same digest as `compose.yaml`;
- the TLC jar in the paper-order verification workflow by SHA-256, checked
  right after download and again by `verification/paper-order/check.sh`.

The hashed Python locks are regenerated by hand with `pip-compile` (see each
app's README); Dependabot only updates their version ranges.

`python scripts/check_ci_pins.py` enforces these rules and the lock coverage
described in `apps/platform/README.md` and `apps/mcp/README.md`. The Supply
chain CI job runs it. Each pin is a single line, so it can be reverted on its
own; run the script afterwards to see which rule the revert relaxes.

Not pinned: GitHub-hosted runner images (`ubuntu-latest`, `ubuntu-22.04`,
`windows-latest`) and the tools they ship (`docker`, `gh`, `jq`, `rustup`),
Debian packages installed with `apt-get`, the Python patch release chosen by
`setup-python` for `'3.12'`, and `pip-audit` itself in CI.

## Required checks on the exact tag commit

The tag's prepare and read-only preflight jobs must pass before the package-write
job can start. The preflight accepts only check evidence for the exact tag
commit from the repository's own default branch:

- `ci.yml`: Python lint, Supply chain, Build & Test, E2E Smoke Test, and MCP range
  compatibility for both supported Python versions.
- `compose.yml`: Build and verify the local stack, including the actual build,
  paired restore, and separate-role shared-mode checks.

Normal required evidence is a push run. Only a commit that was the head of a
push to the default branch can have the required CI push run. An intermediate
commit in a multi-commit push does not qualify. The Compose push path filter can omit
a documentation-only commit; in that case, manually run **Compose deployment**
on the default branch while its head is the intended release SHA. The branch
workflow dispatch runs the full stack. A skipped PR Compose check, a run on
another commit, or an earlier successful run superseded by a red or pending run
does not qualify. If CI has been re-run, require a complete passing attempt
(re-run **all** jobs if needed). TLC and Kani are explicitly advisory; the
evidence records that they are not applicable to this gate, never as pass.

Before pushing a tag, a release maintainer should check default-branch rules
restrict unreviewed workflow changes and confirm the version-tag ruleset
limits creation to authorized maintainers and blocks updates/deletions.
Do not rely on the tag workflow to protect against a principal who can already
alter the trusted workflows, create arbitrary release tags, or write to GHCR.
Ruleset configuration remains a maintainer task; this change does not edit it.

The successful preflight retains `qbt-release-ci-<run>-<attempt>` containing
repo/SHA and platform-reported workflow, run, attempt and job IDs. Publish
checks the artifact checksum and current Release run ID/attempt before image
push. A partial Release rerun cannot reuse the previous preflight; use
**Re-run all jobs** before any first publication. The read-only CI collector
runs after packaging, then rechecks both workflow runs after collecting jobs.
GitHub has no atomic cross-workflow snapshot, and CI can still change after
this final read while publication settles. Independent, authorized verification
of branch/tag protections and a disposable-tag exercise remain pending (#338).
An unavailable
API, missing evidence, unexpected skip or failed check blocks publication.
Manual Release dry runs are non-publishing rehearsals, and are not release
approval.

Run the fixture-only failure and success tests with:
`python -m unittest discover -s scripts -p 'test_release_ci_gate.py'`.
No actual Git tag, GitHub Release or registry writes are needed.
