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

After the packaged-byte CLI smoke, retain its tested config ID and prepare a
single-platform OCI archive. Stage the official pinned Linux AMD64 Grype
binary and a current cache from the trusted advisory database source.

```bash
python3 scripts/release_oci_candidate.py \
  --archive "$archive" --tested-config "$smoke_image_id" --source "$release_commit" \
  --grype "$grype" --database-cache "$db_cache" --report-out "$report" > candidate.json
```

The helper copies the bounded archive into a private temporary directory,
validates its manifests, stored layers and decoded layer digests, and runs
the pinned Grype binary directly on those staged OCI bytes. It checks the
archive hash again after scanning. The original source path and any supplied
SBOM are not scanner inputs. The optional `--sbom` input is explicitly
non-authoritative diagnostic inventory, not proof of package coverage.
Archive size is capped at 4 GiB, with 2 GiB decoded per layer and 6 GiB per
image. Keep raw reports private until reviewed for sharing.

Missing, stale, filtered, suppressed, unrated or High/Critical results block.
This local helper does not establish trusted runner custody, advisory cache
provenance, or independent approval. It always reports
`"promotion_allowed": false`. There is no OCI publishing helper or OCI write
path in this PR. Do not wire or enable one until #343 has a trusted hosted
scanner, authenticated scan/approval and immutable artifact handoff, current
receipt revalidation, and serialized digest-preserving registry publication
with readback. The existing release path is unchanged by the OCI rehearsal.
