# Exact Repeat: check the retained image and executable identity offline

For an old-digest canary ([#341](https://github.com/ILayZ/QBT/issues/341)),
prepare the following on an isolated operator machine:

1. From the trusted original run record, get its immutable
   `ghcr.io/<owner>/qbt-platform@sha256:<digest>` and the archived SHA-256 of
   its original CLI replay manifest. Do not recalculate these expectations
   from the candidate files.
2. Get `platform-image.txt` and `platform-checksums.txt` from the **same**
   verified release evidence. Supply the checksum file's SHA-256 from an
   independently authenticated record, such as a prior signed operator
   inventory, or a separately verified attestation if one exists. The
   ordinary historical QBT release does **not** attest this checksum file.
   Do not derive the expected SHA-256 by hashing the candidate file. If no
   trusted pin exists, mark the canary BLOCKED, even if the image's own
   provenance verifies. Verify the pinned image itself independently.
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
  --expected-platform-checksums-sha256 "$TRUSTED_PLATFORM_CHECKSUMS_SHA256" \
  --manifest ./original-manifest.json \
  --platform-image ./platform-image.txt \
  --platform-checksums ./platform-checksums.txt \
  --extracted-cli ./historical-qbt
```

The checker requires an isolated, trusted Linux operator environment with
system `libxxhash.so.0` (`libxxhash0` on Debian/Ubuntu). It never loads software
from the historical image. It validates the archived manifest and release
checksum-file pins, then computes SHA-256 and xxh3-128 over the same bounded
read of the extracted executable. SHA-256 must match the pinned release
checksum entry and xxh3-128 must match both the release entry and the
manifest. XXH3 is a compatibility fingerprint, not a provenance signature.
The immutable reference is checked against the release image file. The
output is a local identity check conditional on the supplied trusted pins;
archive it alongside the provenance and replay evidence. A nonzero exit
blocks this canary; missing historical artifacts are not a reason to retry
against a newer build.

This is an identity check, not a registry lookup, signature verification,
proof of which image supplied the file, retention test, dataset/input
validation, or an exact replay. It checks the manifest envelope and leg
identity fields, not every nested Rust spec field. The actual historical QBT CLI must still
validate the original replay context and demonstrate the expected output
under the pinned image. Follow the [shared recovery sequence](shared-recovery.md)
for freeze, per-build drain, paired recovery and rollback.
