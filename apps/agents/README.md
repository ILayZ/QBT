# QBT Agents

**Research and paper trading only.** Some commands are completely offline; the
model collector and Alpaca Paper runner make network requests. There is no live
order route. Start with the [Agents MVP index](README-mvp.md) for deployment,
safety boundaries and component guides.

| Entry point | Network | Credentials and dependencies |
| --- | --- | --- |
| `python -m apps.agents run` / `replay` | None | None; Python standard library |
| [Agent Lab](README-lab.md): `lab`, `lab_gate`, `lab_report`, `lab_forward` | None | None; standard library, local inputs and SQLite for forward capture |
| [Lab model collector](README-lab-forward.md#collect-proposals-from-a-model) | `collect` calls the configured OpenAI or Anthropic HTTPS endpoint; `configure` and `audit` are local | Provider API credential for `collect`; standard library and local SQLite |
| [`paper_poll`](README-alpaca.md) | Alpaca Paper and market-data HTTPS and configured model-provider HTTPS | Alpaca Paper and model-provider keys, PostgreSQL and `psycopg` |
| [`deploy.supervisor`](deploy/README.md) | PostgreSQL on the private staging network; fixture venue and policy | Staging database credentials and `psycopg`; no broker or model keys |

## Offline fixture prototype

The [first Agents MVP slice](https://github.com/ILayZ/QBT/issues/210) is a
standalone fixture simulator, not the QBT engine or a simulator calibrated
against real broker fills. Only the following offline `run` and `replay`
commands are described below.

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

For provenance, store the complete journal's SHA-256 output separately at capture
time and pass it to replay as `--expected-journal-sha256 DIGEST`. Without that
external anchor, a fully regenerated but internally consistent file can still
replay. Bars and proposals are capped at 2 MiB each; replay journals at 32 MiB.
For an incremental, checkpointed offline simulation use the Rust `qbt paper`
command; the Python scripted fixture intentionally runs from immutable inputs
and can be rerun from the start without provider or venue calls.
