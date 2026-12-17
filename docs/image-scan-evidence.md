# Offline release image scan evidence

The [release vulnerability policy](release-workflow.md#image-vulnerability-and-exception-policy)
is a human sign-off. This check is neither a scanner nor a publication gate.
After scanning the final Linux runtime image, manually normalize the full,
unfiltered result and the maintained exception records. Then run:

~~~sh
python scripts/check_image_scan_evidence.py --evidence scan-evidence.json \
  --image-digest "$RELEASE_IMAGE_DIGEST" --source-commit "$RELEASE_COMMIT" \
  --maintainer "$APPROVED_SIGNER"
~~~

Take the image digest, full source SHA, and approved maintainers or verified
delegates from the independent release checklist, not from the scanner JSON.
Repeat the maintainer flag for other authorized approvers. Leave it out if
there are no exceptions. A successful result prints
`ready_for_maintainer_review`; invalid or blocking evidence exits nonzero
and prints `BLOCK`. The current UTC clock is the evidence review time.

## Normalized JSON version 1

Fields and enum values are case-sensitive. Substitute actual scanner values,
full digest and source SHA, and actual UTC times; the following is schematic:

~~~json
{
  "schema": "qbt-image-scan-v1",
  "image_digest": "sha256:<64 lowercase hex characters>",
  "source_commit": "<40 lowercase hex characters>",
  "scanner": {"name": "<maintained scanner>", "version": "<installed version>"},
  "database": {"version": "<advisory DB version>", "updated_at": "2026-01-01T10:00:00Z", "snapshot_ref": null},
  "scanned_at": "2026-01-01T11:00:00Z",
  "scopes": {
    "os": {"complete": true, "packages": 20},
    "language": {"complete": true, "packages": 5}
  },
  "findings": [],
  "exceptions": []
}
~~~

- Both scopes must have completed judging the **final image**, not the build
  environment. Record the inventory counts, including OS packages installed
  through apt and runtime language packages; the check rejects missing,
  incomplete, or empty scopes. Only use an empty findings array if the full
  scan reported none. An unavailable scan does not become an empty result.
- Times use UTC with seconds and a literal `Z`. The scan must be at or
  after the recorded DB refresh and no later than review. The stored DB
  must be current within 24 hours at review, also bounding the age of the
  scan. For an offline snapshot, provide its version/date and a verifiable
  snapshot ID or record in `snapshot_ref`; labeling a snapshot doesn't
  bypass the age limit. Verify independently that the installed scanner
  version is maintained and its advisory database is current.
- Each finding has `scope` (`os` or `language`), `advisory` (exact advisory
  ID), `package` (use a package identity specific enough to distinguish
  ecosystems/variants), `version` (affected installed version), `severity`
  (`critical`, `high`, `medium`, `low`, or `negligible`), and the assessment
  booleans `actively_exploited` and `remotely_reachable`. Resolve unknown
  severity, reachability and exploitation before sign-off; do not convert
  unknowns to clean values. Set `triage` to null for High/Critical, or to
  `{"owner":"<owner>","review_at":"<UTC timestamp>"}` for other findings.
- Each exception matches the exact four finding identity fields (`scope`,
  `advisory`, `package`, `version`) and `image_digest`. Include
  `reachable` and `mitigation_effective` (booleans), `mitigation`
  (assessment and controls even if none), `tracking_issue`, `approver`,
  `approved_at`, `expires_at`, and `next_patched_release_at` (UTC date or
  null when not yet known). An exception must be approved and unexpired,
  have no more than 30 days between approval and expiry, and expire
  by the next patched release when recorded. Active exploitation or remote
  reachability cannot be excepted without an effective mitigation. Reopen
  the decision for changed advisory evidence or a different image.
- Attach the raw scan and approved exception records to the restricted
  release checklist. The normalized file is a declaration: the check
  cannot authenticate the scanner, the release ref, inventory counts,
  findings completeness or reachability, an approver's identity/authority,
  evidence freshness independent of declared dates, or whether the next
  patched release is known. A competent maintainer must verify those facts.
  The command does not query any network, scan an image, or publish a release.

## Exact OCI candidate verification (preflight helper, not a publication gate)

After the packaged-byte CLI smoke has passed, retain its tested Docker config
image ID while preparing a single-platform OCI archive. Generate a Syft JSON
inventory from that OCI archive, not from a Docker tag or source checkout:

```bash
syft scan "oci-archive:$archive" -o "syft-json=$sbom"
python3 scripts/release_oci_candidate.py \
  --archive "$archive" --sbom "$sbom" \
  --tested-config "$smoke_image_id" --source "$release_commit" > candidate.json
```

The helper checks the OCI manifest, config and stored layer bytes against their
descriptors; it also checks decompressed layer digests against the smoke-tested
config's `diff_ids`. It requires Linux AMD64, the queued source revision and
both Debian and Python entries in Syft's inventory from the same manifest and
config. The receipt binds the OCI archive and SBOM SHA-256s. The config ID must
come from the earlier packaged-byte smoke, not a fresh inspection of the
proposed OCI archive. An SBOM is inventory evidence, not vulnerability evidence.

For a local, non-publishing vulnerability check, supply the pinned official
Grype v0.122.1 Linux AMD64 binary and a cache prepared with
`GRYPE_DB_CACHE_DIR="$db_cache" grype db update`. Add
`--grype "$grype" --database-cache "$db_cache" --report-out "$report"`
to the verifier command above. The verifier checks the binary SHA-256, runs
Grype itself against the exact checked SBOM in a fresh explicit configuration,
and binds the raw report hash in the receipt. Missing, stale, filtered,
suppressed, unrated or High/Critical results block; the helper makes no
exceptions and approves no Medium/Low/Negligible triage. The report file
must not already exist. Keep raw reports private until reviewed for sharing.

This helper does **not** close #343. The release wiring still needs to:
1. Run in a read-only job after the packaged-byte CLI smoke, starting from
   its transferred Docker archive and recorded config ID. Convert once to a
   single-platform OCI archive, generate the Syft inventory from that
   archive with a pinned scanner, and run the pinned Grype verifier.
2. Transfer the OCI archive, SBOM, raw scan, and receipt to the publisher,
   with the receipt hash carried independently in a job output. Recheck
   the source tag, receipt/asset hashes, database age and any independently
   approved triage or exceptions immediately before publication.
3. Preserve the verified OCI manifest digest during upload (e.g. with
   `skopeo copy --preserve-digests`); reuse a pre-existing tag only if
   the exact digest matches. Verify the tag, immutable manifest, and
   config remotely before attestation or drafting release assets. No
   Docker push that reserializes the approved manifest or silent retries
   on ambiguous registry errors.

A helper pass must not be interpreted as permission to publish.

The separate `publish_approved_oci` library function rehearses the digest
reconciliation in step 3. It rechecks archive/config/manifest identity, the
GitHub source and lack of an existing release, and the registry tag. It
copies with digest preservation only on confirmed tag absence and refuses
a differing manifest even if its image config is the same. It is not
called by the release CLI or GitHub Actions. Its tests use a fake registry;
actual GHCR transport and check-then-copy concurrency against other writers
remain unverified. Keep promotion serialized and do not enable this helper
until a private, independently attributable maintainer review handoff exists.
