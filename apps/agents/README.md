# QBT Agents: offline paper prototype

This is a small, independent application for [the first Agents MVP slice](https://github.com/ILayZ/QBT/issues/210).
It is not the QBT engine or a broker simulator calibrated against real fills. It cannot connect to a model provider,
market data source, exchange, or broker, and has no credentials, live-order path, services, or third-party dependencies.

## Run and verify

From the repository root with Python 3.12:

```sh
python3 -m apps.agents run \
  --symbol BTC-USD --cash 1000 --max-weight 0.5 \
  --bars apps/agents/examples/bars.csv \
  --decisions apps/agents/examples/decisions.json > /tmp/qbt-agent.jsonl

python3 -m apps.agents replay \
  --bars apps/agents/examples/bars.csv \
  --journal /tmp/qbt-agent.jsonl > /tmp/qbt-agent-replay.jsonl

cmp /tmp/qbt-agent.jsonl /tmp/qbt-agent-replay.jsonl
python3 -m unittest discover -s apps/agents/tests -v
```

The example buys 20 units at the second bar's open (25), rejects a proposed 90% allocation against a 50% cap,
then sells the 20 units at the fourth bar's open (20). The last proposal expires without a next bar;
the final portfolio holds 900 units of quote currency and no position.

The CSV has the exact header `timestamp,open,close`; each timestamp identifies the bar start, has an explicit RFC 3339
offset with whole seconds, and must strictly increase after conversion to UTC. The user supplies complete, already
closed bars; the fixture doesn't infer duration or check market sessions or missing intervals. Prices are positive
and the entire run uses one instrument and one quote currency. The decisions file is a JSON array with exactly one
proposal per bar: `{"action":"hold"}` or `{"action":"target_weight","weight":"0.5"}`. Decimal inputs use fixed-point
strings, at most eight fraction digits, not JSON numbers or exponent notation.

## Timing, accounting and evidence

- At each open, the simulator either applies the preceding bar's approved target or does nothing. At each subsequent
  close, the scripted provider sees only that closed bar and the current paper portfolio. A rejected proposal or
  HOLD creates no order. An approved target of zero exits at the next available open.
- The target is sized against equity at the execution open and floored to whole quantity steps of `0.00000001`. The
  cap limits target exposure at that rebalancing price, not subsequent mark-to-market drift. There are no fees, spread,
  partial fills, liquidity checks, leverage, short positions, currency conversion, or cross-instrument orders.
- The versioned JSONL includes the input byte fingerprint, settings, per-bar snapshots, proposals, policy decisions,
  pending targets, fills or no-ops, expiry and final portfolio. It is an experiment artifact, not a crash-safe journal,
  signature, or proof against deliberately regenerated history. Treat it and the inputs as trusted local fixture data.
- Replay uses the recorded proposals directly, without invoking a decision provider. It verifies the dataset fingerprint
  and rejects any mismatch between the supplied journal and reconstructed canonical bytes. The cap and ledger are
  recalculated, not accepted from the original output.
- Invalid input produces exit code 2 and no JSONL on standard output. The example is intentionally bounded to 10,000
  bars; redirection, file retention and authentication are left to the caller.
