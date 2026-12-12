# RES-03: PR verification evidence (advisory v1)

This advisory verifier summarizes independently collected GitHub Actions checks.
It does not change branch protection, release policy, or review requirements.
An exit code of zero means only that this prototype's applicable checks passed.

| Tier (first match) | Paths | Required observations |
| --- | --- | --- |
| High | Rust, SQL, agent/platform/web/MCP/SDK/CLI paths, workflows, migrations, Cargo manifests/lock, Docker and Compose definitions | Python lint, Build & Test, Supply chain, E2E Smoke Test |
| Docs | Only root or docs-directory Markdown | Runtime checks not applicable to this prototype |
| Standard | All other paths | Python lint, Build & Test, Supply chain |

The jobs above already run in `.github/workflows/ci.yml`. Build & Test and E2E
summaries are not independent review evidence and do not prove every relevant
step ran. The existing PostgreSQL conformance and test-discovery protections
(#367 and #351), advisory formal checks (#355), and exact-SHA release gates
(#338) remain authoritative in their own lanes. Compose is deliberately not
counted: its job may report success when its deployment steps are skipped.

## Trusted inputs and output

A trusted caller must obtain the current PR number, base/head and actual tested
commit from GitHub, independently of any candidate manifest. The same caller
must collect all old and new changed paths (including both sides of renames),
match jobs to their workflow and latest attempt via GitHub control-plane
metadata, and confirm the run used the intended PR and tested tree. Do not mix
head and merge-commit runs, substitute an older successful attempt, truncate
paginated metadata, or accept a snapshot from a PR checkout/comment/artifact.
Job names and a GitHub App slug alone do not authenticate a run. Artifact
identity and SHA-256 are optional facts in the trusted snapshot; a caller
that supplies them must verify both independently. No artifact is executed.

Run the validator only from a trusted checkout. It opens local JSON files,
does not use a network or credential, and never invokes PR code. It rejects
duplicate keys, malformed metadata, mismatched identity or SHA, ambiguous
latest-job records, and future or expired snapshots. The manifest is verified
by rebuilding it from that independently acquired snapshot, not by accepting
a claimed success or counting self-reported tests.

```sh
python scripts/check_pr_evidence.py --trusted-snapshot /trusted/snapshot.json \
  --repo ILayZ/QBT --pr 382 --base "$BASE_SHA" --head "$HEAD_SHA" \
  --tested "$TESTED_SHA" > verification-evidence.json
# Optional: repeat with --verify verification-evidence.json to compare a candidate.
python -m unittest discover -s scripts -p 'test_check_pr_evidence.py'
```

A queued or running job has null conclusion and completion time, and remains pending.

Exit codes: 0 = covered observations verified (or not applicable); 1 = valid
report with missing, pending, skipped, failed or stale requirements; 2 = invalid input
or candidate mismatch. Workflow/job observations older than 24 hours are stale;
recollect metadata and rerun checks on the exact current candidate when needed.
The [schema and synthetic examples](examples/pr-evidence/) have fixed timestamps, so use the unit tests to replay
them at their fixture time rather than attempting to use them as live evidence.

## Rollout and gaps

The [read-only GitHub collector](pr-ci-observation.md) can report the exact
PR head and Actions attempt as a separate observation. It is not a trusted
tested-tree snapshot.

A PR cannot make itself trusted by including a manifest or a snapshot shaped
like one. The observer and verifier are controlled outside the PR.

## Hosted observation and recovery

The separate **PR evidence (observe only)** workflow runs on the repository's
default branch after a PR's ordinary CI completes. It checks out only its own
trusted workflow revision. The checkout uses read-only Contents permission;
the observer process receives no token and only reads the public QBT API.
An API limit or incomplete response results in an unavailable receipt. It never
downloads candidate artifacts, restores caches, runs PR code, creates a PR
status, or posts a PR comment.

For each required job, CI explicitly checks out the platform-provided
`github.sha` and verifies the actual `HEAD` before executing candidate tests.
The observer validates the source workflow ID, run, attempt and GitHub-reported
checkout assertion for each covered job. It checks that the tested merge has
the approved base/head parents, that all successful jobs ran their required
steps, and that both the base and tested merge contain exactly the CI workflow
bytes shipped with the trusted observer. A PR changing that CI definition
does not qualify for positive hosted evidence. This does not prove which
internal assertions or candidate test code ran; the existing release gates
and independent reviews remain separate.

In the observer run, open the **pr-verification-evidence** artifact (retained for
14 days). Use `trusted-snapshot.json` to rebuild `verification-evidence.json`.
`provenance.json` records the source run, attempt and workflow ID, observer
revision and interpreter version, and exact-head GitHub review metadata.
Reviews, including approvals, never substitute for required jobs. Check
`github-pr-observation.json` for the separate skipped, pending and missing
counts. Skipped and pending jobs can have a null per-job tested SHA and never
earn credit. A required job with a reported result but no valid checkout
assertion makes the bundle unavailable rather than partially verified.
The bundle is not an attestation of the E2E binary digest or exact test tool
versions, and does not contain candidate payloads.

If the run has no unique PR association (as may happen for fork PRs), is
superseded, targets a moved base, differs from the trusted CI definition, or
is cancelled before a required checkout assertion, the artifact contains
`unavailable.json` instead of a verification manifest. Receipts and summaries
include the source run, attempt, head and PR when present. Docs-only PRs
instead get `not-applicable.json`, with applicable paths and no tested SHA.
Sync a stale branch and rerun full CI, then use the PR number and CI run ID
in the observer run title to locate the matching artifact. The observer
allocates a fresh output directory and refuses to overwrite a previous bundle;
runner or filesystem failures can still prevent artifact retention.
A modified CI definition must be reviewed as a normal change and landed
before using it as a new baseline. A partial rerun never borrows a job from an
older attempt. Absence of positive evidence is not an approval or a merge block.

The observer first becomes available once this workflow is on the default
branch. Rehearse on an independently reviewed Rust/agent/DB PR: retain (1) a
positive bundle with all required jobs and (2) a failed, skipped or stale
record that grants no positive verification for the affected requirement.
Record the links in #372. Baseline-failing/patched-passing proof is deliberately
marked `not_run`, not inferred from ordinary job success. Until an independently
reviewed baseline run and exception registry exist, no exceptions apply;
a claimed exception never changes verification. Policy enforcement, release
gates and branch protection are unchanged.
