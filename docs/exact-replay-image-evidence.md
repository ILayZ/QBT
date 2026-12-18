# Exact Repeat: check the retained image and executable identity offline

For an old-digest canary ([#341](https://github.com/ILayZ/QBT/issues/341)),
prepare the following on an isolated operator machine:

1. From the trusted original run record, get its immutable
   `ghcr.io/<owner>/qbt-platform@sha256:<digest>` and the archived SHA-256 of
   its original CLI replay manifest. Do not recalculate these expectations
   from the candidate files.
2. Get `platform-image.txt` and `platform-checksums.txt` from the **same**
   verified release evidence. Verify image provenance and the authenticity
   of the release evidence independently before trusting these files.
3. Identify the historical image by that digest, not by a tag; obtain
   `/usr/local/bin/qbt` from that verified image without starting the
   container. Do not use the separately built GitHub Linux CLI asset.
   For an already verified image present in the local Docker store:

   ```sh
   (
     set -eu
     container=$(docker create --pull=never "$ORIGINAL_IMAGE_REF")
     trap 'docker rm "$container" >/dev/null' EXIT
     docker cp "$container:/usr/local/bin/qbt" ./historical-qbt
   )
   ```

From the repository root:

```sh
python3 scripts/check_exact_replay_image.py \
  --expected-image "$ORIGINAL_IMAGE_REF" \
  --expected-manifest-sha256 "$ARCHIVED_MANIFEST_SHA256" \
  --manifest ./original-manifest.json \
  --platform-image ./platform-image.txt \
  --platform-checksums ./platform-checksums.txt \
  --extracted-cli ./historical-qbt
```

The check reads local files only. It binds the original manifest bytes to
the archived SHA-256, compares the manifest's executable xxh3-128 with the
platform release entry, compares the extracted bytes with that entry's
SHA-256, and checks the recorded immutable image reference. The check does
not recompute xxh3-128 for the extracted file: the independently verified
checksum file is the evidence that its two digest lines describe the same
executable. Archive the
result alongside (not instead of) the provenance and replay evidence. A
nonzero exit blocks this canary; missing historical artifacts are not a
reason to retry against a newer build.

This is an identity check, not a registry lookup, signature verification,
proof of which image supplied the file, retention test, dataset/input
validation, or an exact replay. The actual historical QBT CLI must still
validate the original replay context and demonstrate the expected output
under the pinned image. Follow the [shared recovery sequence](shared-recovery.md)
for freeze, per-build drain, paired recovery and rollback.
