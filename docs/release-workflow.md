# Release workflow

A version tag such as `v0.1.0` runs the Release workflow on the tagged commit.
After the builds and checks pass, the workflow pushes the Linux platform image
to GHCR and creates a **draft** GitHub Release. Creating/pushing the tag and
later publishing the draft are separate release decisions. A draft does not hide
the image: tag builds push it to the registry before the draft is created.

## Dry run

Once this workflow is available on the default branch (or a fork's default
branch), select **Actions → Release → Run workflow** and choose the ref to test.
A manual run builds with the synthetic version `v0.0.0-rc.1`, scans the local image,
checks the assets and uploads `qbt-release-assets` to the Actions run. It does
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
