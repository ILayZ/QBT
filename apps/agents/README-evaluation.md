# Compare offline agent experiments

[QBT #213](https://github.com/ILayZ/QBT/issues/213) compares two captured, explicitly versioned model policies
with a deterministic scheduled-allocation baseline using the existing **local** paper fixture.
Run and replay use no credentials, provider SDK, or network. A model name in an input describes the captured policy;
it does not cause the CLI to contact that model.

## Example

From the repository root with Python 3.12:

```sh
cat >/tmp/qbt-eval-spec.json <<'JSON'
{
  "version": 1,
  "symbol": "BTC-USD",
  "initial_cash": "1000",
  "max_weight": "0.5",
  "baseline": {"quote_per_interval": "100", "every_bars": 2},
  "models": [
    {
      "id": "alpha",
      "provider": "local-stub",
      "model": "alpha-v1",
      "revision": "fixture-01",
      "cost": {"amount_usd": "0.014", "source": "fixture_estimate"},
      "proposals": [
        {"action": "target_weight", "weight": "0.5"},
        {"action": "target_weight", "weight": "0.9"},
        {"action": "target_weight", "weight": "0"},
        {"action": "hold"},
        {"action": "target_weight", "weight": "0.25"}
      ]
    },
    {
      "id": "beta",
      "provider": "local-stub",
      "model": "beta-v2",
      "revision": "fixture-02",
      "proposals": [
        {"action": "hold"}, {"action": "hold"}, {"action": "hold"},
        {"action": "hold"}, {"action": "hold"}
      ]
    }
  ]
}
JSON

python3 -m apps.agents.evaluation run \
  --bars apps/agents/examples/bars.csv --spec /tmp/qbt-eval-spec.json > /tmp/qbt-eval.json

python3 -m apps.agents.evaluation replay \
  --bars apps/agents/examples/bars.csv --report /tmp/qbt-eval.json > /tmp/qbt-eval-replayed.json

cmp /tmp/qbt-eval.json /tmp/qbt-eval-replayed.json
```

The example is intentionally not an investment conclusion. The Alpha fixture finishes at 900 quote-currency units,
has 30.77% maximum drawdown, and had one of five proposals rejected. Beta holds cash and pays no trading costs,
but its model cost is **unavailable**, not zero. A model cost may be supplied separately in USD with the source
`fixture_estimate` or `provider_receipt`; the evaluator does not authenticate receipts and never subtracts the
reported USD amount from a possibly different portfolio quote currency. The baseline uses no models.

## Comparability and measurements

- All participants receive the same closed market bars, use the same fixed-point execution fixture, start with the
  same cash, and have the same maximum target weight. Each has an independent portfolio; cash, position and equity
  in an observation naturally differ after different past decisions.
- The baseline approximates DCA within the target-weight vocabulary. At bar zero and each `every_bars` interval, it
  prices a fixed contribution from its existing cash at the observed close, limited by remaining cash and exposure
  headroom. It floors the resulting target weight and executes at the next available open. It is not a fixed-notional
  order, may rebalance down if a gap lifts the starting weight above target, and is not the existing Rust QBT DCA
  strategy. It assumes no external cash flows.
- The report carries the exact dataset SHA-256, common simulator assumptions, all three full journals and journal
  hashes, final equity, return, maximum close-to-close drawdown (including initial equity), number of fills, gross
  traded notional (buys plus sells), turnover as gross notional / initial cash, and risk verdict counts. Risk
  rejection rate divides rejections by **all** proposals, including HOLD. Allow is not a guarantee of a fill.
  Pairwise summary and timestamped disagreements compare canonical intents, not text or trade returns.
- Replay reconstructs each journal from recorded intents, checks shared settings and the published baseline rule,
  recomputes all metrics and diffs, and requires exact bytes. It never invokes a provider. The experimenter must
  trust the originally recorded intents, IDs/revisions and cost provenance; this is not a signed attestation.
- No fees, liquidity model, spread, partial fills, venue reconciliation, or external cash flows are simulated here.
  Venue paper results and Rust QBT results are different evidence. Do not rank the three sources together without
  matching calendar, market data/timeframe, fees, size/exposure, cash flows, order timing, and period boundaries.

Programmatic users can pass two `Candidate` values containing independent implementations of
`paper.DecisionProvider` to `evaluation.evaluate`; the CLI only uses recorded policies. Record realized identity
and metered cost at the gateway boundary if running real providers separately. Do not reuse mutable provider state
or cost counters across supposedly independent candidates.

```sh
python3 -m unittest discover -s apps/agents/tests -p 'test_evaluation.py' -v
```
