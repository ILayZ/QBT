# Look-ahead diagnostics

Run the offline prefix check on one strategy:

```bash
qbt check-lookahead --input data/sample_btc_1h.csv --strategy MomentumSMA
qbt check-lookahead --input data/sample_btc_1h.csv \
  --strategy @examples/rules/close-above-open.json --capital 1800 --daily-limit 10
```

The check compares decisions on the full series with decisions on increasingly
long prefixes, reconstructing the runtime each time. It uses the same strategy
parameters, budgets, fills, and portfolio accounting as an ordinary run. Only
this diagnostic exposes the entire reference input (or the entire prefix) in
the decision context at its current index. Normal backtests and paper sessions
still expose no bars beyond the decision index.
A close decision can fill only at the next open; that is not look-ahead. The
last bar of every prefix is evaluated, but its decision has no fill. Cash flows
are validated against the full input, and only flows inside a prefix can affect
its decisions.

For inputs of up to 2,000 bars, the check uses every length from the strategy's
warm-up (at least two bars) through the full series. For longer inputs it samples
500 evenly spaced lengths from that lower bound and also checks the last two
lengths, deduplicating. It compares all available decisions for each prefix.
A full-length entry denotes the reference; if only the reference or no prefix
fits, no independent comparison was made.

Standard output is JSON with `checked_prefixes`, `comparisons` (the number of
decision pairs actually checked), and `divergence`. A divergence
identifies the earliest observed zero-based decision index and its UTC
timestamp, the prefix length and timestamp bounds, both signals, and the first
differing evaluated rule node when available. Rule values are compared even if
the final signal is unchanged. For example, Boolean nodes are represented as
0 or 1 and unavailable numeric values as null. Unexecuted short-circuit branches
are not traced. Exit status 0 means no observed divergence; 3 means divergence
was found. Exit status 4 is inconclusive (zero comparisons, for example when
the input does not extend past warm-up). Invalid inputs produce an ordinary command error.

This detects dependencies on later bars supplied at runtime construction or
exposed by the diagnostic decision context when they affect a sampled decision
or evaluated node. The latter is a probe: a divergence does not mean that
production backtests expose later bars. The check cannot prove a strategy
causal for arbitrary inputs or unsampled prefixes, and it does not analyze
external files, a clock, or mutable external state.
