# QBT entry timing: one frozen, offline-scored experiment

This is separate from the recurring Agent Lab pilot. It uses no venue
credentials and creates no orders. The operator-supplied holdout contains 576 hours and 111 eligible signals:
spot BTC/USD, Nov 17 through Dec 10, 2026 UTC. The operator recorded the
freeze before starting model collection for this experiment. Origin and
freeze time are not independently attested. The CSV is passed at dispatch,
not redistributed in the public repo. Base64 is transport, not encryption.
Only send the provided public candles as the workflow input.

The CLI pins the CSV, the ordered requests (including routing and response
schema), and the scoring spec. The provenance label is carried on both the
plan and any collector journal summary. To reproduce the CSV hash with
a saved Kraken response (or refetch within Kraken's recent-candle window):

```bash
curl -fsS 'https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60&since=1794873600' -o kraken.json
python3 -m scripts.qbt_timing_kraken kraken.json kraken-holdout.csv
```

The converter rejects gaps, an unclosed final candle, and any hash mismatch.
Kraken's endpoint is rolling; an old window requires a retained source response.
Matching the CSV hash proves the bytes, not who first obtained them or when.

## Dry run

After this workflow is reviewed and present on the default branch (`develop`):

```bash
python3 -c 'import base64,json,sys; print(json.dumps({"holdout_base64":base64.b64encode(open(sys.argv[1],"rb").read()).decode()}))' kraken-holdout.csv > qbt-timing-inputs.json
gh workflow run qbt-timing.yml --repo ILayZ/QBT --ref develop --json < qbt-timing-inputs.json
```

This workflow and CLI are dry-run only. They validate the frozen bytes and
build all 111 request bodies offline. There is no paid input, environment
binding, secret reference, or live CLI flag. Tests exercise a bounded
collector with a fake transport; it is not wired into the workflow.

A paid GitHub run would require a separately reviewed change and an approval
path distinguishable from automation with the same GitHub login. The branch
restriction and a public freeze hash cannot prove human sign-off. The
planned local reservation is $0.1086912 per run, not a billing guarantee.

Each candle is an independent, equal-notional event rather than a portfolio
position. Enter at t+1 or t+2 open; all paths exit at t+3 open. Both entry and
exit use 10 bps fees plus 5 bps adverse slippage. Passing the pre-set screen
requires at least 40 events and at least 5 bps mean advantage against each
fixed baseline. This is descriptive and needs independent replication.
