# RES-03: PR verification evidence (advisory v1)

This offline prototype summarizes already-reported GitHub Actions checks. It does
not change workflows, branch protection, release policy, or review requirements.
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

First review the contract offline, then add a trusted read-only GitHub metadata
collector and retain manifests in observe-only CI. Exercise a genuine PR and
negative cases before proposing any enforcement. Check workflow identity/version,
base/head linkage, job steps, reviewers, tools and artifact provenance in the
collector; this prototype does not establish those facts from strings in JSON.
Baseline failing/patched passing proof, independently authorized exceptions,
reviewer identity, tool versions, #376 integration and policy enforcement are
follow-ups. In particular, a PR cannot make itself trusted by including a
manifest or a snapshot shaped like one: the collector and verifier must be
controlled outside the PR. No branch protection changes without approval.
