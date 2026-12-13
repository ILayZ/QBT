# RES-03: PR verification evidence (advisory v1)

This advisory verifier summarizes independently collected GitHub Actions checks.
It does not change branch protection, release policy, or review requirements.
An exit code of zero means only that this prototype's applicable checks passed.

| Tier (first match) | Paths | Required observations |
| --- | --- | --- |
| High | Rust, SQL, agent/platform/web/MCP/SDK/CLI paths, workflows, migrations, Cargo manifests/lock, Docker and Compose definitions, evidence controls and schema | Python lint, Build & Test, Supply chain, E2E Smoke Test |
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

After the core upload a separate one-minute step writes the optional public-replay-observation artifact. For a non-documentation bundle, `public-replay-observation.json` records the
RES-04 public rehearsal separately. The observer queries GitHub metadata only.
It joins the latest matching PR run to the same base, head and tested merge,
checks the replay workflow against the observer revision, checks both fresh
jobs and the successful SHA-labelled replay step, and retains the two artifact
IDs and GitHub archive digests. These are archive hashes, not manifest pins.
No candidate artifacts are downloaded. The v2 observer compares the full
Git trees for scripts and verification/acceptance plus the executable example
in docs/independent-acceptance.md on the tested merge with the trusted observer
revision. Even unrelated changes within these trees yield `tools_changed`.
The workflow itself must match at both base and merge for its step label
to bind the tested SHA. The pinned tools still exercise candidate-controlled
code that can simulate fixture answers. The observation always carries
`independent=false` and contributes no approval or verification credit.

`not_observed` means no matching run was visible (including path filters).
`pending` and `unsuccessful` describe run status. Failed or skipped jobs yield `unsuccessful`, old jobs yield `stale`. A changed workflow, stale
job, or unavailable metadata cannot produce `replay_observed`. For unavailable
observations the summary and record include a fixed reason. Check metadata
access for `api`, local workflow readability for `local_io`, response shape for `schema`, or identity and consistency
checks for `binding`. Raw errors are omitted. If the replay
finishes after the CI observer, rerun the observer for the same current CI
attempt. After a replay retry use a full rerun so both jobs and artifacts
belong to the new attempt. An unavailable replay leaves the RES-03 gate intact.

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
marked `not_run`, not inferred from ordinary job success.

## High-risk policy verdict (not a required merge check)

`provenance.json` includes the machine-readable `gate` verdict. `eligible`
requires all applicable CI evidence to be verified. For a high-risk change it
also requires an independent exact-head approval and a disposition for the
baseline-regression requirement. A skipped, stale, failed, missing or pending
CI requirement cannot be excepted. Missing or unavailable evidence is never
eligible. The observation job itself stays advisory and retains rejected
evidence for diagnosis.

Maintainers can opt into testing reviewer attribution by setting the repository
Actions variable `QBT_EVIDENCE_REVIEWER_IDS` to a JSON array of independent
reviewers' numeric GitHub user IDs. Leaving it unset grants no approval
authority; a malformed variable emits a `blocked` gate (`reviewer-config`)
while retaining the verified CI snapshot and report. Eligible reviewers must be
individual accounts with a GitHub-reported owner, member, or collaborator
association. The PR author and GitHub-attributed commit authors/committers are
excluded (up to GitHub's 250-commit PR pagination cap); incomplete, >250-commit,
or unattributed contributor data fails closed with a `contributor-attribution`
blocker while still retaining the verified CI bundle. Co-authors named only in
`Co-authored-by:` commit trailers are not resolved to GitHub user IDs by the
REST observer and are not automatically excluded. For each eligible reviewer
the latest decisive review controls; dismissed and stale approvals cannot grant
credit, and a current changes request blocks. Gate-evaluation errors (such as a
review timestamp ahead of the runner clock) likewise emit a `blocked` gate
(`gate-evaluation-error`) rather than discarding the CI bundle. This is GitHub
account-level independence, not proof of distinct humans behind credentials; do
not allowlist shared or automation accounts. Routine approvals never substitute
for a regression test or for CI success.

If the change is not a bug fix, or the defect cannot be reproduced safely in
this CI, an independent reviewer may attach a narrow exception to their
submitted approval. Write substantive single- or multi-line approval prose
(LF or CRLF line endings, up to the 16,000-character total review-body cap)
followed by a blank line and one fenced `qbt-evidence-exception` block at the
end (trailing whitespace/newlines after the closing fence are ignored). Malformed
or out-of-scope blocks are rejected and recorded by fixed reason code in
`gate.rejected_exceptions` without copying review text. Example (substitute the
actual identifiers and dates):

````markdown
Reviewed the report-only behavior and confirmed no runtime bug is being fixed.

```qbt-evidence-exception
{
  "schema": "qbt.pr-regression-exception.v1",
  "repository": "ILayZ/QBT",
  "pull_request": 380,
  "base_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "head_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "tested_sha": "cccccccccccccccccccccccccccccccccccccccc",
  "requirement": "baseline-regression",
  "reason_code": "not_a_bug_fix",
  "rationale": "Adds optional report output without correcting a runtime defect.",
  "expires_at": "2026-12-12T12:00:00Z"
}
```
````

The other allowed reason is `not_reproducible_in_ci`; state why in the rationale
(a single-line, trimmed printable string of 1–512 characters; longer or
non-printable values are rejected as `invalid_exception_reason`).
This does not mark the test as run. The exception applies solely to the
specified repository, pull request, base, head, tested merge and requirement
for at most 24 hours after approval. Applied exceptions keep the GitHub review
ID, numeric reviewer ID, submission time, expiry and rationale for audit.
PR text, candidate files, and self-approval cannot issue exceptions. Note a
REST trust boundary of the unauthenticated advisory observer: GitHub's REST
`pulls/{n}/reviews` endpoint does not report `lastEditedAt` or editor identity,
so a maintainer with write access can edit another reviewer's approval body
under REST. When GraphQL edit provenance (`last_edited_at`, `editor_id`) is
supplied to the gate, edits by any account other than the approving reviewer
(or unattributed edits) are rejected (`review_edited_by_other` /
`review_edit_unattributed`). Any enforcing publisher MUST fetch review edit
provenance via GraphQL (requiring `lastEditedAt == null` or `editor == reviewer`
across `userContentEdits`, failing closed otherwise) or read dispositions from
an author-uneditable source. For a reproducible fix, do not use an exception;
the verdict stays blocked until a trusted paired-regression receipt is supported.

This is a point-in-time evaluation on CI completion, not a live check. The
observer rereads policy-relevant reviews during collection and retains an
unavailable receipt if they changed. An archived eligible verdict does not
stay eligible after a later edit, dismissal, or expiry. Review changes do not
trigger this workflow. To refresh after a review change, rerun the entire
source PR CI workflow on the same current base/head; partial reruns cannot
borrow jobs. If the base or head moved, obtain fresh CI for the new merge
and a disposition bound to its new identities.

For real enforcement, a separately controlled publisher such as a dedicated
GitHub App must re-evaluate on CI and
[review submission, edit, and dismissal events](https://docs.github.com/en/webhooks/webhook-events-and-payloads#pull_request_review),
PR/head and base changes, policy changes, and deadlines. Re-fetch the live
base/head/actual merge, latest run attempt, review identity/association,
latest decisive review and expiry before granting success. Withdraw a
previous positive check when its evidence is invalidated, even if the tested
merge SHA did not change. Missing or unavailable evidence, superseded runs,
stale reviews, and expired exceptions must never leave a passing required
check. Attach the result to the exact tested merge SHA; require the check
from that specific app through the ruleset only after an approved positive
and negative rehearsal. Do not treat a generic Actions job name as source
authentication. No publisher, variable, ruleset, branch protection, release
gate, or merge behavior is changed by shipping this advisory verdict.
