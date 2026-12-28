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
timestamped copy of the exact plan before collection. The journal must be on
a local filesystem that supports hard links. Registration commits and closes
SQLite at a private temporary path before publishing the final filename.
If interrupted before publication, retry the same unused filename; an
existing journal is never overwritten. For an empty file left by older
development code, choose a new path rather than opening it as a valid journal.

A local hash chain detects inconsistent edits, not a row changed and coherently
rehashed together with its entire suffix. A registration receipt alone does
not detect rewritten captures: checkpoint each returned record digest (or
selected journal heads) in independently controlled storage if that matters.
The recorder cannot independently attest to its host clock, provider identity,
or feed authenticity.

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
Once a slot is missed, `status` returns `expired: true`, the missed
`expired_slot` and `expired_at` in UTC, and no next receipt window. Subsequent
records fail with the missed slot's deadline. Do not retry or backfill:
preregister a new experiment on future dates.

The receipt for bar *i* can arrive after bar *i+1* has already opened.
Accordingly, replay applies its proposal at bar *i+1*'s close, eligible to fill
at bar *i+2*'s open. This is one bar slower than the DCA and fixed-rule
baselines. The verdict measures the full workflow including that latency,
not just signal quality. The first decision slot, including each holdout's
first slot, uses a predeclared defer rather than borrowing a proposal from the
previous window. The original observation and proposal remain in
`evidence.json` even when not applied. The comparison and gate specs use the
same shifted action stream. The evidence also includes the registration,
receipt times, per-observation and chained digests, reported costs, and hashes
of the other exported files. Capture costs are logged separately from the
simulation's trading fees and slippage.

## Collect proposals from a model

`lab_collector` turns a **trusted closed-bar packet** into a model proposal.
It doesn't fetch the feed or place orders. A feed adapter or scheduler supplies
the packet and invokes one bounded tick per closed bar. See the [hourly BTC/USD
runner and offline rehearsal](README-lab-feed.md). The collector uses
direct TLS to a fixed OpenAI, Anthropic, or Lab-only OpenRouter endpoint, pins a single dated
model for each journal, and requires exactly `{"action":"buy"}` or
`{"action":"defer"}`. The user message carries only the current closed bar;
there is no broker, tool execution, or future data. Put research instructions
in the separately supplied prompt file, not in the feed.

1. Preregister with the dated model ID and SHA-256 of the UTF-8 prompt file.
2. Before the first open, configure the same journal once with the provider,
   model and spend settings. The config has the fields of
   [ModelConfig](model_gateway.py). Set `max_calls` and
   `max_reserved_nano_usd` to cover the whole preregistered run. Configuration
   rejects a partial budget or a request cap too small for the prompt and a
   maximum-sized observation. Price inputs are operator-supplied nano-USD per
   token, not lookup results.
3. At each close, supply JSON with exactly `feed_id`, `symbol`, `bar_open`,
   `bar_close`, `open` and `close`. Match the preregistered symbol/feed and
   next slot; timestamps are canonical UTC and prices are positive decimal
   strings. The trusted feed adapter must verify that the candle is final.
   Provide the corresponding provider key to the collector process via
   `QBT_LAB_MODEL_API_KEY`; never write it into a config or capture file.

```sh
python -m apps.agents.lab_collector configure --journal capture.sqlite3 --config model.json --prompt prompt.txt
python -m apps.agents.lab_collector collect --journal capture.sqlite3 --input closed-bar.json --prompt prompt.txt
python -m apps.agents.lab_collector audit --journal capture.sqlite3 > collector-audit.json
```

The collector reserves one slot and its maximum estimated cost in SQLite
**before** sending a request. Concurrent invocations and restarts do not
resend a reserved slot. A successful reply writes the capture and receipt in
the same transaction. A timeout, invalid reply, or missed deadline never
writes a synthetic defer. The command exits 3 on a failed model attempt and
2 on rejected input. After ambiguous process death, audit reports `reserved`:
the request may have been sent. Restart with a new future experiment rather
than retrying the affected run. A provider might charge for a timed-out
request. The cap bounds locally authorized reservations, not provider billing;
preflight token sizing is a conservative byte estimate and usage is checked
afterward. Audit shows usage where available, estimated cost, reservation and
request digest. The capture rounds estimated USD cost up to the recorder's
eight-decimal precision. Keep the audit alongside the offline export.

Manual records are disabled once the collector is configured. Completed
journals still export and replay through the original offline commands with
no credentials or model calls. The test suite uses injected transports and does not call paid models.

### OpenRouter (Lab only)

Use provider `openrouter` and model `openai/gpt-5.4-nano-20260317` in
the collector config, and the same dated ID in `plan.model_id`. The paper
agent model gateway still accepts only its original direct providers.
OpenRouter requests use its fixed HTTPS Chat Completions endpoint, the
standard OpenAI route only, no fallback, strict structured output, and a
price filter derived from the sealed per-token rates. The adapter rejects
other reported providers, unexpected model IDs, missing cost, reported
cost above the sealed rates applied to reported tokens (with a one nano-USD
rounding allowance, never above the reservation), and invalid or over-limit
usage. Lower reported costs, including zero, are accepted; the check is a
ceiling, not a billing reconciliation. OpenRouter may normalize the dated route to its canonical response ID
`openai/gpt-5.4-nano`; that label is not independent proof of the
underlying weights. Receipt cost remains the local token-based estimate,
not an invoice. Use a dedicated spend-capped OpenRouter key, stored outside
the checkout.

Before arming an unattended run, make one bounded, structured-output
request with synthetic input outside the journal. A model-list or key
check is not inference preflight. Use a new future registration and
separate journal for a provider switch. Preserve the old journal and do
not remove its terminal marker, resume, or backfill its slots.

For a separate offline estimated cost and incremental value diagnostic on an
existing collector journal, see [RES-06 cost reporting](README-lab-cost.md).
