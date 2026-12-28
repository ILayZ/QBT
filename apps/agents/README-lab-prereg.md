# Independent Agent Lab preregistration

Lab gate replay proves reproducibility, not when a candidate was frozen or
what its authors had seen. This optional, offline workflow adds an independently
witnessed commitment. It does not change the Lab gate, capture process, or
trading permissions.

## Custody and review

1. **Researcher:** freeze the candidate set, ranking, thresholds, date
   windows, exclusions, seeds and code revision. Commit the exact prompt
   and nonsecret model configuration (provider, pinned model version,
   parameters, fallback). In the assumptions file record data lineage,
   instrument, timezone, capital/contributions, fill and latency assumptions,
   costs, missing-decision treatment, and final pass and stop rules. Include
   digests of any external inputs not explicitly supplied to this tool.
2. **Holdout custodian:** retain sole access to a separate, chronological,
   nonoverlapping final plan and dataset, with any needed embargo. The
   custodian generates the commitment using the exact bytes without
   exposing sealed files to the researcher. Check data and feature lineage:
   byte differences alone cannot establish independence.
3. **Independent anchor witness:** receive the commitment digest before
   any screen results are inspected; attest receipt time using an
   independently maintained clock. Introduce and pin the witness/custodian
   keys through a trusted channel separate from the experiment. Keep an
   access-controlled, append-only registry of receipts and unique run IDs,
   including failures and abandoned runs. Don't accept self-issued evidence
   or keys supplied by the researcher after the fact.
4. **Custodian:** check the reproducible screen against the frozen rules,
   provenance and registry. Sign an unlock only when satisfied; evaluate the
   sealed holdout once, after verifying the unlock, and seal the final report.
   Refusal means no unlock receipt. A failure, material change, or early peek
   consumes that holdout; don't tune and rerun it as though unseen.
5. **Human review:** independently replay the report or reconcile the venue
   evidence and review assumptions, access logs and integrity receipts.
   A valid bundle is ready for human review, never automatic promotion.

Keep outcome categories separate: **scripted** means deterministic or
fixture simulation (mechanics only); **captured** means recorded policy/model
decisions with simulated fills (include capture failures and coverage);
**paper-venue** means observed paper orders and fills (include reconciled
receipts and venue assumptions). None implies live performance. A category
in the receipt is a declaration, not proof.

## Offline commands

Requires Python 3.11+ and OpenSSL 3 with Ed25519. The test generates throwaway
keys. For real runs, the witness and custodian independently hold their
respective private keys outside QBT and the evidence bundle. Configure each
public key and its independently verified fingerprint (the DER public key
SHA-256 as bare lowercase hex, not the PEM hash):

~~~sh
openssl pkey -pubin -in witness.pub -outform DER | openssl dgst -sha256 -r | cut -d' ' -f1
openssl pkey -pubin -in custodian.pub -outform DER | openssl dgst -sha256 -r | cut -d' ' -f1
~~~

First the custodian generates the hash-only commitment and obtains its
receipt subject:

~~~sh
python -m apps.agents.lab_prereg commit --run trial-01 --outcome captured \
  --plan screen-plan.json --prompt prompt.txt --model model.json \
  --dataset screen-bars.csv --assumptions assumptions.md \
  --final-plan sealed-plan.json --final-dataset sealed-bars.csv > commitment.json
python -m apps.agents.lab_prereg subject --commitment commitment.json
~~~

The witness takes SUBJECT from the latter output, sets its independently
observed UTC time, and signs the exact receipt bytes. Keep tool-generated
commitment and receipt JSON unchanged: reformatting the canonical bytes will
fail verification. Assume the receipts
directory exists. The following time is an example, not provided by QBT:

~~~sh
python -m apps.agents.lab_prereg receipt --event anchor --subject "$SUBJECT" \
  --at 2026-01-01T10:00:00Z > receipts/anchor.json
openssl pkeyutl -sign -rawin -inkey witness.private \
  -in receipts/anchor.json -out receipts/anchor.sig
~~~

Use these common arguments in Bash and verify **before inspecting the screen**:

~~~sh
common=(--commitment commitment.json --receipts receipts
  --anchor-key witness.pub --anchor-pin "$WITNESS_PIN"
  --custodian-key custodian.pub --custodian-pin "$CUSTODIAN_PIN"
  --plan screen-plan.json --prompt prompt.txt --model model.json
  --dataset screen-bars.csv --assumptions assumptions.md)
python -m apps.agents.lab_prereg verify screen "${common[@]}"
~~~

The custodian uses the existing gate/comparator to evaluate and verify the
screen. If approved, get an unlock subject:

~~~sh
python -m apps.agents.lab_prereg subject --commitment commitment.json --screen-report screen.json
~~~

Repeat the receipt and signing commands with the custodian's private key,
event/filenames changed to unlock, and the actual approval time.
Verify **before opening the sealed files**:

~~~sh
python -m apps.agents.lab_prereg verify unlock "${common[@]}" --screen-report screen.json
~~~

After the untouched final evaluation, calculate the report receipt subject:

~~~sh
python -m apps.agents.lab_prereg subject --commitment commitment.json \
  --screen-report screen.json --unlock-receipt receipts/unlock.json --final-report final.json
~~~

Sign the report receipt with the custodian key, event/filenames changed to
report, and the actual report-sealing time. Then run:

~~~sh
python -m apps.agents.lab_prereg verify final "${common[@]}" --screen-report screen.json \
  --final-plan sealed-plan.json --final-dataset sealed-bars.csv --final-report final.json
~~~

Among verification phases, only final reads the sealed files. It checks matching
input and report bytes, pinned signatures, and signed anchor < unlock < report
times. A local file date or Git author timestamp doesn't prove chronology;
a signature proves only what its key holder asserted. The tool cannot prove
independent clocks or people, nonoverlapping information, absence of peeking or
hidden retries, or correctness of report computations. Long-lived key custody,
receipt retention, and acceptance of a real team run are operational decisions.
The verifier prints the run ID and verified receipt digests for registry checks.
Receipt digests hash the exact signed JSON, not the detached signature file.
Nothing is uploaded by QBT.

For repeated searches, freeze and retain a common
[experiment family and screening ledger](README-lab-family.md). Put its
independently retained plan digest in the preregistered assumptions. A
complete ledger is inventory, not proof of custody or eligibility to unlock.
