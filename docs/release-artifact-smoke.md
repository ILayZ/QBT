# Release artifact smoke evidence

The release builds publish individual Linux and Windows executables, not a
separate installer archive. Each native runner tests the exact staged file after
copying it into the release assets. The platform runner tests the embedded CLI
from the exact saved Docker archive after reloading it. No network is available
to the image during that smoke.

The small fixture goes through dataset inspection and produces a nonempty
filled ledger. Exact replay must produce the same ledger bytes. A JSON receipt
binds the outcome to the queued source SHA and artifact SHA-256. The image
receipt also records the loaded image configuration ID and embedded CLI
SHA-256. The receipt is written only after the checks succeed.

Packaging verifies both executable receipts against the downloaded assets and
checks the reloaded platform CLI SHA-256 against its pre-save checksum.
All three smoke receipts ship with the release and are listed in
`checksums.txt`. They are smoke evidence, not provenance attestations.
The publication job rechecks both executable receipts and the downloaded
image archive before attesting or publishing anything. Missing receipts or
different bytes stop that job. The image publication command also refuses
to push or reuse a tag if Docker loads a config ID other than the smoke-tested
ID. A hosted non-publishing Release dry run is required before merge; regular
CI does not exercise this runner/image handoff. The archive SHA-256 is not the registry
manifest digest; existing registry validation must still verify the published
artifact's configuration identity, and a digest-bound security scan is
separate work (#343). These receipts do not substitute for native integration
tests, required CI for the source SHA, provenance, or independent acceptance.

For a local native smoke, use a previously built or downloaded trusted
executable and its exact source SHA:
```bash
python scripts/release_artifact_smoke.py smoke \
  --artifact /path/to/qbt --source FULL_SOURCE_SHA > smoke-local.json
```
