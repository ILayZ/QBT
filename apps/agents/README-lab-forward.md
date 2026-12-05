# Forward shadow capture

Use the local recorder to preregister **future** fixed-cadence bars, capture
proposals alongside the observations they came from, then replay the completed
run offline. The recorder never calls a broker, a market-data API or a model.
A separate trusted collector supplies one closed bar and its proposal at a
time. This initial version is for uninterrupted feeds (for example 24/7 spot
markets), not exchange calendars with overnight gaps or holidays.

## Register the plan before the first bar opens

Create `plan.json` with these fields:

- `version`: integer `1`.
- `feed_id`, `model_id`: exact instrument-feed and versioned model identifiers.
- `prompt_sha256`: SHA-256 of the exact prompt bytes, 64 lowercase hex characters.
- `engine_git_sha`: pinned 40-character QBT Git commit. Run the recorder and
  replay at that revision; the recorder records the operator's pin rather than
  verifying a deployed binary or provider identity.
- `start`, `end`: exact UTC bar-open timestamps in `YYYY-MM-DDTHH:MM:SSZ`
  format, defining the half-open capture range. `bar_seconds` is the fixed
  bar duration. The end must align with the cadence.
- `gate`: the same structure as [shadow-spec.json](examples/agent-lab/shadow-spec.json),
  **omitting** `gate.lab_spec.agent_actions`. Freeze symbol, cash, contribution
  interval, execution costs, train/holdout indices and thresholds here. Index
  zero is `start`. The gate rejects windows with no eligible contributions.

```sh
python -m apps.agents.lab_forward register --journal capture.sqlite3 --input plan.json
python -m apps.agents.lab_forward status --journal capture.sqlite3
```

Registration prints a SHA-256 receipt. Keep the receipt and an independent
timestamped copy of the exact plan before collection. A local hash chain
detects inconsistent edits, not full rewrites or clock changes by an operator
with access to the machine. It does not prove a provider ran the pinned model,
that a feed was genuine, or that a third party witnessed the run.

## Record, then replay

Each `capture.json` contains the exact registered `feed_id`, `model_id` and
`prompt_sha256`, the current slot's `bar_open` UTC timestamp, decimal strings
`open`, `close`, `cost_usd` (reported model cost; use `"0"` for no paid call),
and a `proposal` of `"buy"` or `"defer"`. Use observed data available by the
receipt deadline. Do not send API keys or raw prompt contents to the recorder.

```sh
python -m apps.agents.lab_forward record --journal capture.sqlite3 --input capture.json
# After collecting every slot:
python -m apps.agents.lab_forward export --journal capture.sqlite3 > forward.zip
unzip forward.zip -d forward
python -m apps.agents.lab run --bars forward/bars.csv --spec forward/comparison-spec.json > comparison.json
python -m apps.agents.lab_gate run --bars forward/bars.csv --spec forward/shadow-spec.json > gate.json
python -m apps.agents.lab_report --comparison comparison.json --gate gate.json --output report.html
```

The receipt window is **from that bar's close, inclusive, to the next close,
exclusive**. Duplicate, skipped, early and late submissions are rejected.
Once a slot is missed, the exact capture cannot be completed; do not backfill
or silently omit it. Start a newly preregistered experiment on future dates.

The receipt for bar *i* can arrive after bar *i+1* has already opened.
Accordingly, replay applies its proposal at bar *i+1*'s close, eligible to fill
at bar *i+2*'s open. The first decision slot, including each holdout's first
slot, uses a predeclared defer rather than borrowing a proposal from the
previous window. The original observation and proposal remain in
`evidence.json` even when not applied. The comparison and gate specs use the
same shifted action stream. The evidence also includes the registration,
receipt times, per-observation and chained digests, reported costs, and hashes
of the other exported files. Capture costs are logged separately from the
simulation's trading fees and slippage.
