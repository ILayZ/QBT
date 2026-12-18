# Independent acceptance pilot (#376)

This first stage checks the consistency of freeze records offline. It grants no merge authority.
Existing [RES-03 controls](pr-verification-evidence.md) still apply.

| Change | Pilot selection |
| --- | --- |
| Accounting, fees, liquidity, execution and retries | Include |
| Agent permissions, persistent state, crash recovery | Include |
| Protocol, API and observable compatibility changes | Include |
| Internal refactoring | Include if an invariant may change |
| Cosmetic UI and prose | Ordinary review and CI |

## Role prompts and handoff

1. **Supervisor** — Pin the repository, issue, base commit and positive revision. Package only the specification, public contracts, agreed invariants and approved clarifications. Hash those exact bytes into the task. Keep a current task registry outside PR control.
2. **Acceptance designer** — Work in a fresh isolated session without repository, network, prior chat, developer tests or rationale. Ask for clarification before freezing. Write black-box examples, boundary cases and adversarial sequences. Tie every expected result to a requirement. Return a self-contained test bundle and dependency pins.
3. **Custodian** — Run the trusted freeze tool with the actual session and model. Record the canonical manifest digest and storage time in an independent append-only log before releasing implementation access. Keep the bundle private. Record the earliest implementation access granted to the designer from the access service. If custody or access history is unknown, report independence as unverified. Never substitute the PR timestamp.
4. **Developer** — Start after freeze. Implement from the same specification and add unit tests without reading the hidden suite. Submit a pinned candidate.
5. **Reviewer** — Inspect both streams after submission. Record uncovered requirements, conflicting interpretations, dispositions and residual risks. A developer cannot waive a failure. Material changes require a new revision, a fresh blind session and a new freeze. Retain failed versions.

## Reproduce the file contract

Run from the repository root with Bash and GNU coreutils. These synthetic timestamps and local files demonstrate formatting only. The bundle is opaque and never executed.

```bash
set -eu
d=$(mktemp -d)
printf 'Pending orders survive restart' > "$d/inputs"
printf 'restart test' > "$d/bundle"
spec=$(sha256sum "$d/inputs" | cut -d' ' -f1)
cat > "$d/task" <<EOF
{"repository":"ILayZ/QBT","issue":376,"revision":1,"issued_at":"2026-12-13T00:59:00Z",
 "base_sha":"$(git rev-parse HEAD)","inputs_sha256":"$spec"}
EOF
tool=(python scripts/acceptance_freeze.py "$d/task" "$d/inputs" "$d/bundle")
"${tool[@]}" freeze --model example --session demo --frozen-at 2026-12-13T01:00:00Z > "$d/manifest"
pin=$(sha256sum "$d/manifest" | cut -d' ' -f1)
cat > "$d/receipt" <<EOF
{"manifest_sha256":"$pin","recorded_at":"2026-12-13T01:00:01Z",
 "first_access_at":"2026-12-13T01:00:02Z"}
EOF
"${tool[@]}" verify "$d/manifest" "$d/receipt"
```

The pin covers the canonical RES-03 JSON serialization including its final newline. Use the exact freeze output. Whole-second UTC ties between storage and access fail closed. Use immutable regular files in an isolated workspace. Anyone controlling both the task and receipt can fabricate a consistent history. This tool cannot prove isolation, suite quality or provenance.

## Signed records

The supervisor supplies the current task including registry issuance time
`issued_at` and the trusted public keys outside PR control. The issuance time
must be no later than the freeze. Use Linux with OpenSSH and immutable files.
Inputs and bundle must be regular files. The final path component cannot be
a symlink. The supervisor must also secure parent directories against writes.

Run `python scripts/acceptance_freeze.py TASK INPUTS BUNDLE verify-signed MANIFEST CUSTODY ACCESS KEYS`.
The keys JSON maps `custody` and `access` to distinct Ed25519 public keys
(the base64 field of each OpenSSH public key). Each service signs its own
canonical bytes using RES-03 canonical() (Python json.dumps with sort_keys=True,
indent=2, ensure_ascii=True and allow_nan=False, followed by a single LF,
encoded as UTF-8). Sign these exact
bytes using `ssh-keygen -Y sign -f PRIVATE_KEY -n NAMESPACE RECORD`
in its own environment. Supply the resulting detached signatures beside
the records with the suffix `.sig`. Never pass private keys to this tool.

| Record | Namespace | Required fields |
| --- | --- | --- |
| Custody | qbt-custody-v1 | source, session, manifest_sha256, recorded_at |
| Access | qbt-access-v1 | source, session, manifest_sha256, first_access_at |

The two sources must differ. Both records must identify the frozen session
and manifest. The access service must report the earliest grant for that session.
Signatures authenticate statements. They cannot establish log completeness,
ownership of the two keys by independent parties or truthful service clocks.
The unsigned `verify` example above is for consistency rehearsals only.
Never fall back to it after a signed verification failure.

## Prospective encrypted-suite pilot (RES-04.7–.9 readiness)

[Ilia's proposal](https://github.com/ILayZ/QBT/issues/376#issuecomment-7824113136)
uses an encrypted acceptance bundle to keep a prospective suite hidden until
the implementation candidate is locked. The first pilot keeps the ciphertext
in private retention and publishes only commitments and a redacted advisory
result. Encryption protects visibility; it does not prove custody, independence
or access-log completeness.

**Status: BLOCKED for verified blind execution.** This runbook does not start a
pilot, create a hidden suite, provision custody, issue signatures, or change
branch protection. Current public or procedural rehearsals do not establish the
control boundary. Sign-off remains observe-only.

### Readiness checklist

Record the outcome and an evidence reference for each check in a supervisor
record outside PR-author control. Before marking readiness, name the record
location and its accountable owner in the pilot handoff, and verify that the
PR author cannot modify or delete it. Until that is demonstrated, the control
is a blocker, not a pass. The actual location and owner are chosen during setup.

| Step | Check before a real trial |
| --- | --- |
| .7 Scope | Pin the issue, approved specification, base commit, acceptance owner and risk tier. Reclassify if candidate paths materially change. #338 is an eligible **type** of release-gate change; work already underway before suite freeze does not become prospective retroactively. |
| .8 Inputs | Record the digest of the exact contract-only inputs, designer session/model and any approved clarifications. The designer gets no implementation diff, developer tests, rationale, or prior development chat. Record first implementation access separately. |
| .8 Freeze | Pin immutable references for the plaintext suite commitment and ciphertext digest before implementation begins. Keep the suite and any private manifest, key or expected results out of developer-accessible repos, artifacts and chat. |
| .9 Custody | Identify the independent custodian, access-log owner and runner; record their authorities and retention. Verify the developer and PR-author principals cannot read plaintext, key or designer transcript, replace commitments, or modify/delete audit evidence. A different model using the same access is not a boundary. |
| .9 Negative controls | Use a disposable dummy object to demonstrate denial for both principals, including relevant list/read and write/delete permissions. Verify a failed check produces no passing/advisory acceptance credit; never test these controls with the real suite or key. |
| .9 Runner | Verify that candidate code cannot access the decryption key, expected results, or privileged credentials. Use only a reviewed, isolated runner; no hidden cases in PR-controlled CI. |

Pin the ciphertext SHA-256 separately in the supervisor record; the current
plaintext freeze and signed custody receipt do not cover it. The isolated
runner still needs a reviewed ciphertext verification step; today's tools
do not implement it.

### Handoff to RES-04.10–.11 and RES-03

Before any decryption, the supervisor records the exact PR, base SHA, head SHA
and tested merge commit/tree. The independent ledger must support the sequence
**suite freeze → implementation access → candidate lock → first authorized
release to the runner → execution**. Record any earlier access or missing log
coverage as unavailable, not blind. Candidate changes restart the candidate
check; material contract changes require a fresh suite. Once cases are revealed
to the implementation side, the same suite is regression-only for changes made
with that knowledge.

On the authorized runner, verify the pinned ciphertext and plaintext commitments
and execute only against the locked candidate. Keep the redacted verdict
(passed, failed, unavailable, or not applicable) in a separate advisory
record bound to the exact candidate and frozen suite. The existing
[RES-03 evidence contract](pr-verification-evidence.md) has neither an acceptance
suite slot nor this vocabulary. [#372](https://github.com/ILayZ/QBT/issues/372)
tracks the advisory, non-gating contract extension. Until then, do not
substitute a CI requirement status or alter the RES-03 gate.
Retain the receipt and detailed cases in private custody. Compare the advisory finding against ordinary CI/review for the same
candidate, and record added findings, latency, cost and limitations. Do not
disclose the one-time key, alter branch protection or treat this advisory result
as an independent human approval.

## Remaining pilot work

Collect trusted receipts and run 3–5 historical cases against both ordinary and independently designed suites. Include a seeded mismatch that passes developer tests and a correct control. Run untrusted code without secrets or write privileges, reject empty discovery and bind results to base, head and tested merge SHA in the trusted observer. Compare unique defects, false positives, elapsed time and model spend per case. Record limitations and a rollout recommendation before considering enforcement. No protection changes without maintainer authorization.

## Public registration and replay rehearsal

The RES-04 public replay workflow exercises the paper decimal contract in
`verification/acceptance`. The registration job freezes the public files, publishes
a 14-day registration artifact and passes its artifact ID and canonical SHA-256
to a fresh runner. The runner rechecks the contract, cases, base and run attempt.
Rerun all jobs together. A partial retry deliberately rejects the older registration.

PR runs use the synthetic merge revision for both tools and candidate and are
untrusted. Once installed on the default branch, dispatch from reviewed develop
with any fetchable full candidate commit SHA. No branch reachability or review
claim is made, including for fork objects. This separates the tool and
candidate revisions. Check the workflow SHA, run ID, attempt and artifact ID in
Actions. A dispatch is a module comparison and makes no PR merge claim.

Only the candidate module from the exact Git blob enters a read-only, unprivileged,
network-disabled container. The host compares bounded output with expected values.
The ordinary example is 1.25. Both variants must pass it. The seeded variant
relaxes the positive guard and must fail only case index 1 (zero). A changed guard,
missing Docker, unavailable digest, malformed response or unexpected outcome fails
the job. Inspect the job log for infrastructure errors and replay.json for completed
comparisons. A fixture-aware candidate can fake answers.

These fixtures are public. The registration time is a runner clock sample and
the replay start records job ordering only. Neither establishes first access by
a designer. Reports explicitly set independent=false. Keep confidential suites
out of Actions artifacts accessible to developers. Private suite custody, an
external access log and independent review remain prerequisites for blind use.

### Reading public replay reports

The v2 report includes event, ref, tool SHA, registration artifact ID, tested
SHA, expected failures and verdict. A dispatch leaves candidate_base null.
Its registration task uses the tool revision as the fixture reference and
makes no ancestry claim. The fixed issuance time is synthetic. Custody is
always unsigned-runner-clock. This rehearsal never attempts signed verification.
Check provenance against GitHub before use because PR code can forge every
field. A retained report can describe a failed comparison. Require a passed
verdict and successful jobs. The probe uses the Python 3.15 image pinned by
apps/agents/deploy/Dockerfile. Main CI runs the replay unit tests on 3.12.

## RES-04.6 signed pilot and enforcement decision

**Keep observe-only mode.** Five known historical differences were reproduced
with the benefit of seeing the fixes. The hosted signed rehearsal uses public
cases and two throwaway keys created by one job. Neither establishes independent
discovery. No private suite or persistent signing material belongs in PR CI.
The signed pilot currently covers only the positive decimal parser contract.

### Procedure for an unseen case

1. The supervisor supplies the current task and approved input bytes to a
   fresh designer workspace. Disable repository, developer context and network
   access. Record the actual model, session, design time and metered spend.
2. Freeze a private JSON array of 1–64 unique inputs using the freeze CLI.
   Each object has value and expected strings (1–64 printable ASCII characters).
   Expected output is fixed-point text preserving scale, or invalid. Lock the
   canonical manifest SHA-256 in the supervisor registry before implementation
   access. The custodian and access service issue separate signed records using
   the namespaces above. Never give the runner either private key.
3. On a trusted Linux runner use reviewed tools outside the candidate checkout.
   Pre-pull the exact IMAGE digest in scripts/acceptance_replay.py. Fetch the
   tested merge and its two parents into a clean supervisor-managed Git checkout.
   Verify live GitHub metadata independently before issuing candidate.json.
4. Run `python3 scripts/acceptance_pilot.py SUPERVISOR PACKAGE REPO`. Keep
   all directories immutable and private. Use a separate output directory.
   Exit 0 means all cases matched, 1 means a comparison failed, and 2 means
   evidence or execution was unavailable. Never retry with unsigned records.

| Directory | Contents |
| --- | --- |
| SUPERVISOR | task.json and keys.json as above, selection.json containing only manifest_sha256, and candidate.json containing repository, pull_request, base_sha, head_sha and tested_sha |
| PACKAGE | manifest.json, inputs, cases.json, custody, custody.sig, access and access.sig (regular files up to 64 KiB each) |
| REPO | Checkout at tested_sha with parents base_sha and head_sha in that order |

The container receives the parser and input values. Expected answers, keys,
and signed statements stay outside. Treat counts, hashes and timing as private
because repeated queries could leak information. The report binds the selected
manifest and candidate but does not authenticate the supervisor, prove service
independence, verify the absence of earlier access or prove that cases are novel.

An independent reviewer must reconcile the frozen criteria with the full
baseline, disposition each discrepancy and record residual risk. Before
reconsidering enforcement, collect 3–5 unseen cases with externally verifiable
access records, reviewer attribution, unique defects, false positives, elapsed
time and actual model spend or a documented measurement gap. Keep any
protection change subject to separate maintainer authorization.

### Signed pilot v2 review notes

Use Git 2.38+ with complete history and a disposable, writable Git object
database. The checked-out revision and supervisor files must stay immutable.
Git reconstructs a clean merge with merge-tree --write-tree and checks both
ordered parents and the entire tree. Conflicts, incomplete history or differing
merge strategies make the result unavailable. The runner stages all eleven
input files as regular files of at most 64 KiB without following final symlinks.

Compare the reported OpenSSH SHA256 fingerprints against the current external
registry for both roles. The supervisor must remove expired or revoked keys
before issuing keys.json. The CLI verifies the supplied pins only. Neither a
self-reported record timestamp nor a signature establishes current key validity.

Exit 1 includes mismatches, crashes, timeouts and malformed responses. The
failure count is null when the probe could not return a usable comparison.
Exit 2 includes invalid evidence, an unverifiable merge and a failed Docker
image preflight. Ambiguous nonzero container exits after preflight count as
failures. Neither nonzero status grants acceptance credit. The signed smoke
runs in its own workflow and does not participate in the public replay join.

A missing, non-regular, empty or oversized parser is a failed candidate
(`invalid_module`). Its module digest and mismatch count are null. Each
execution also checks that 1.25 parses successfully outside the private
case count. A reject-all parser fails with `positive_control`.

## Procedural experiment 1

Use this explicit research mode only for the pinned, reviewed paper parser
at da2db11ee0efff1e73a1222df2a6690b831d92d5. It is never a fallback for
failed signed verification. It cannot grant approval or affect the RES-03
verdict. No key, signature or access-time assertion is required or inferred.

### Retrospective protocol and selection bias

The supervisor saw the **private cases.json**, the implementation, developer
tests and public cases before choosing the decimal-bound mutation family.
The first public baseline ran before scoring but after that exposure. There
was no independent preregistration. Designer blindness is an unverified
process assertion based on a fresh conversation and a contract-only brief.
The reported differences are descriptive, with no unbiased estimate of
incremental detection or evidence of independent discovery.

The panel compares the original with every legal single +1 or -1 edit to a
finite repetition bound in FIXED_DECIMAL and the existing zero-value control.
Retain all variants. This is one experiment. The eight mutants share a parser.

### Reproduce a v2 score

1. Use a clean, reviewed supervisor checkout of the exact PR head with full
   history. Keep it separate from the PR runner. Never run unreviewed code
   with private inputs. Actions measures only public data. Both modes require
   CPython 3.12. The baseline pin includes the exact patch version, script,
   probe and fixture hashes, variant identities and outcomes. Use the same
   patch as the hosted workflow (3.12.16). Full build strings and timings are
   recorded separately and excluded from the pin.
2. Before scoring, publish the public baseline marker, PR head, successful
   Actions run ID and attempt in a timestamped PR comment. Verify them in
   GitHub and retain the comment URL privately. Supply those exact values
   below. The CLI checks HEAD and recomputes the baseline. Run metadata is
   operator supplied and unauthenticated. A later repeat cannot establish
   earlier blindness. In future experiments, register the mutation rule
   before the supervisor sees any hidden case.
3. Use the supervisor archive with supervisor/task.json, supervisor/selection.json,
   package/inputs, package/cases.json and package/manifest.json under PRIVATE_FOLDER.
   A flat custody transfer is incomplete. Copy its three package files into
   package/ without reformatting. Obtain the current task from the supervisor
   registry. After independently verifying the selected canonical manifest
   digest against that registry, create supervisor/selection.json with exactly
   one field, e.g. `{"manifest_sha256":"<64 lowercase hex characters>"}`.
   Never trust a PR-supplied selection or derive the trusted pin solely from
   an unverified handoff. The unsigned check recomputes the manifest and
   compares the supplied selection. It detects drift. No custody, access
   chronology or protection against a dishonest supervisor is verified.
4. Keep the folder and output private and outside the checkout. The shared
   loader permits 1–64 unique values and 1–64 printable ASCII characters per
   field. Require valid and invalid controls and at least one additional input.
   The private runner handles only the reviewed pinned snapshot and its
   deterministic edits. It is not a general sandbox.

```bash
umask 077
python3 scripts/acceptance_procedural.py score "$PRIVATE_FOLDER" "$BASELINE_PIN" \
  --run-id "$RUN_ID" --attempt "$ATTEMPT" --pr-head "$PR_HEAD" > "$PRIVATE_REPORT"
```

Exit 0 means the original matched, 1 means a private disagreement on the
original and 2 means invalid evidence or unavailable execution. Original
execution errors invalidate the experiment. A mutant layer timeout or probe
error leaves a null outcome and a redacted per-layer error. Report those
separately from semantic mismatches. Do not count incomplete layers as
passes or unique detections. Check the zero control completed successfully
before interpreting results. Compare counts per mutant, excluding public
inputs and the sanity value from the additional layer. Measurements in
timings_ns separate snapshots from unit, public, private and additional
subprocess durations. Timings include process startup. The unit module
has a different workload from either fixture set. Compare within the same
host and never treat these timings as model spend or full CI latency.
