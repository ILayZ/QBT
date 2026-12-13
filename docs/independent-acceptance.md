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

## Remaining pilot work

Collect trusted receipts and run 3–5 historical cases against both ordinary and independently designed suites. Include a seeded mismatch that passes developer tests and a correct control. Run untrusted code without secrets or write privileges, reject empty discovery and bind results to base, head and tested merge SHA in the trusted observer. Compare unique defects, false positives, elapsed time and model spend per case. Record limitations and a rollout recommendation before considering enforcement. No protection changes without maintainer authorization.
