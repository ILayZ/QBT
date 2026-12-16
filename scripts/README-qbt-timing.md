# QBT entry timing: one frozen, offline-scored experiment

This is separate from the recurring Agent Lab pilot. It uses no venue
credentials and creates no orders. The 576-hour Kraken BTC/USD holdout
(Nov 17 through Dec 10, 2026 UTC) was frozen before collecting any model
answers. It has 111 eligible signals. The frozen CSV is supplied at manual
dispatch; it is not checked into QBT. Base64 is transport, not encryption.
Only send the provided public candles as the workflow input.

## Dry run

After this workflow is reviewed and present on the default branch (`develop`):

```bash
python3 -c 'import base64,json,sys; print(json.dumps({"holdout_base64":base64.b64encode(open(sys.argv[1],"rb").read()).decode()}))' kraken-holdout.csv > qbt-timing-inputs.json
gh workflow run qbt-timing.yml --repo ILayZ/QBT --ref develop --json < qbt-timing-inputs.json
```

Omitting `execute_paid` is the dry-run path and requires no key. The job
validates hashes and builds all 111 request bodies offline. Check its
summary before considering execution. Dry and live jobs use fresh runners.
The one-off cohort/CSV and the OpenAI Nano snapshot are pinned; changing
the date range or prompt requires another reviewed change.

## Paid step (separate approval)

Configure the `qbt-timing-lab` Actions environment to allow only the
`develop` branch, with a dedicated environment secret named
`QBT_LAB_AB_API_KEY`; remove any repository-level copy of that secret.
Use a provider-side cap no larger than $0.20, no reset, and a short expiry.
Do not reuse the key from the recurring pilot. The live job needs
`execute_paid=true` and the exact printed hash in `confirm_freeze`.
It runs only for the owner and blocks workflow re-runs. Separate manual
dispatches are possible; do not dispatch a second paid run after a failure.
Local worst-case reservations are $0.1086912 per run, not a billing guarantee.
The journal retains the pre-call reservation and typed result and stops on
the first error. It includes no headers, key, or raw provider response.
A failed run is not scored as a partial pass. Revoke the dedicated key
when finished.

Each candle is an independent, equal-notional event rather than a portfolio
position. Enter at t+1 or t+2 open; all paths exit at t+3 open. Both entry and
exit use 10 bps fees plus 5 bps adverse slippage. Passing the pre-set screen
requires at least 40 events and at least 5 bps mean advantage against each
fixed baseline. This is descriptive and needs independent replication.
