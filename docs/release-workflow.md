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
after the first release if needed. Re-running a failed tag run pushes the image
tag again, so only re-run while the release is still a draft or absent.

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

## Pinned inputs

Every workflow, not only Release, references actions by full 40-character
commit SHA with a trailing `# vX.Y.Z` comment, for example
`actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0`.
Dependabot (`.github/dependabot.yml`, `github-actions`) proposes SHA bumps and
updates the comment with them; review the upstream diff before merging.
`dtolnay/rust-toolchain` publishes no release tags, so it is pinned to the head
of its `stable` branch (`# stable`) and refreshed by hand: resolve the branch
with `git ls-remote https://github.com/dtolnay/rust-toolchain refs/heads/stable`.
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

`python scripts/check_ci_pins.py` enforces these rules and the lock coverage
described in `apps/platform/README.md` and `apps/mcp/README.md`. The Supply
chain CI job runs it. Each pin is a single line, so it can be reverted on its
own; run the script afterwards to see which rule the revert relaxes.

Not pinned: GitHub-hosted runner images (`ubuntu-latest`, `ubuntu-22.04`,
`windows-latest`) and the tools they ship (`docker`, `gh`, `jq`, `rustup`),
Debian packages installed with `apt-get`, the Python patch release chosen by
`setup-python` for `'3.12'`, and `pip-audit` itself in CI.
