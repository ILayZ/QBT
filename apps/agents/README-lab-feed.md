# Hourly Agent Lab feed runner

The runner gets exactly one closed BTC/USD bar and hands it to the existing
[collector](README-lab-forward.md#collect-proposals-from-a-model). It has no
trading adapter, customer endpoint, or live-order functionality. The
collector still owns the durable reservation, receipt and proposal. A hosted
experiment and any paid model access belong to #227, not to this runner.

## Rehearse offline first

From the repository root:

```sh
python -m unittest apps.agents.tests.test_lab_feed -v
```

The test drives all 168 hourly slots through the real collector with fake
feed/model transports and a controlled clock. Every tick starts from SQLite
rather than an in-memory cursor. It checks final-bar selection, restart,
duplicates, expiry and deterministic export and CLI replay. The 40/64/64
train/holdout split, with contributions every 24 bars and maximum deferral
2 bars, also exercises both optional v3 sensitivity ranges. Synthetic results
test operations, not strategy performance.

Use `--mode fixture` to test a real local timer without outbound requests.
Preregister with feed ID `fixture:spot:btc-usd:1h:v1` and configure provider
`openai`, model ID `fixture-2030-01-01`. This mode generates synthetic hourly
prices and a fixed BUY response; it does not read the environment's model
credential. Nominal token receipts in fixture mode are synthetic. Its plan
and model identity are intentionally incompatible with Kraken mode.

## Run one tick

Before the first bar opens, follow the [plan and collector instructions](README-lab-forward.md).
Set `bar_seconds` to 3600, `gate.lab_spec.symbol` to `BTC/USD`, and choose an
exact UTC hour for the start. For Kraken mode use the feed ID
`kraken:spot:btc-usd:1h:v1` and a separately approved pinned model.
An illustrative seven-day plan uses `train: [0,40]`,
`holdouts: [[40,104],[104,168]]`, `thresholds.min_bars: 40`,
`lab_spec.every_bars: 24` and `lab_spec.max_deferral_bars: 2`. Review the
remaining frozen thresholds, costs, budget and prompt before registration.
Do not reuse fixture registration as live evidence.

```sh
python -m apps.agents.lab_feed --mode fixture --journal capture.sqlite3 --prompt prompt.txt
# After separate authorization, use --mode kraken with its own configured journal.
```

[Kraken spot OHLC](https://docs.kraken.com/api-reference/market-data/get-ohlc-data)
is fetched by direct TLS, without credentials or redirects. The adapter
rejects the wrong pair/slot and never consumes Kraken's last, uncommitted row.
It sends only the six collector fields; no unrelated OHLC rows, payloads or
headers are logged. The journal's receipt window is close-inclusive, next
close-exclusive. A tick makes up to three feed reads (at most 5 seconds
per read, 1 second between retryable failures). This includes known temporary
[Kraken API errors](https://support.kraken.com/articles/360001491786-api-error-messages)
returned in an HTTP 200 response. A hard transport deadline stops the current
tick without an immediate retry because the read may still be in flight.
A later timer invocation may try the unattempted slot before expiry. Model calls are never
retried by this runner. Neither a feed error nor a model failure makes a
synthetic DEFER.

Within a tick, finished connection/read errors, HTTP 429 or 5xx, an expected
candle not yet finalized, and JSON errors consisting only of
`EAPI:Rate limit exceeded`, `EService:Unavailable` or `EService:Busy` may
retry. Other 4xx responses, malformed payloads and unknown or mixed API
errors end the tick. The retry delay and deadline still apply.

The parser regression uses an unchanged [public Kraken response](tests/fixtures/kraken_btcusd_ohlc_20261208.json)
recorded on 2026-12-08 at 19:08 UTC, with `pair=XBTUSD&interval=60&since=1796745600`.
It verifies the last closed row is accepted and the unfinished row is not.
The rest of the rehearsal, including API error fixtures, runs offline;
no paid model or live order was used.

### Outcomes and logs

Journal rows and collector audit receipts are the durable evidence for
captured, failed or reserved model attempts. A missing, unattempted slot
becomes expired based on the registered deadline. Retain the scheduler's
JSON lines for feed-only diagnostics, keyed by registration digest and slot;
they do not authorize a retry or advance the journal. Keep the final outcome
for each slot separately from transient feed diagnostics.

| Exit | Outcome | Operator action |
| --- | --- | --- |
| 0 | `waiting_for_close`, `captured`, `already_captured`, `complete` | On `complete`, stop the timer and export. |
| 2 | Invalid setup or unreadable journal | Check plan, prompt, collector configuration and local permissions. |
| 3 | `slot_expired`, `model_failed`, `model_reserved` | Stop the timer. Audit; never resume/backfill that slot. For a recorded attempt, inspect the receipt before assuming no provider charge. |
| 4 | `feed_unavailable` | Inspect the sanitized reason; the next tick may retry while the slot is open. |

A persisted `model_failed` is terminal even for a transient provider error:
the slot cannot be retried, and the experiment cannot produce a complete
replay. A collector instance commits the unique slot reservation in SQLite
before model I/O. It does not hold a database lock during that call. A
concurrent tick may see `model_reserved` while the first call finishes; it
must never start another call for that slot. Use a single scheduler in normal
operation.

## Private systemd runbook (example, not installed)

Run this under a dedicated unprivileged user, from a pinned, read-only
checkout, with a private writable state directory on a persistent local disk
(0700), and no inbound ports. Verify host UTC time synchronization, and allow
only the intended outbound providers in deployment. Keep the live model
credential in a root-owned 0600 service environment file managed outside the
repository (or your secret manager); no broker credentials are needed. Do not
copy secrets into the prompt, plan, timer, logs or evidence exports.

A sample oneshot service, initially in fixture mode:

```ini
[Service]
Type=oneshot
User=qbt-lab
WorkingDirectory=/opt/qbt
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/qbt-lab
TimeoutStartSec=90s
ExecStart=/usr/bin/python3 -m apps.agents.lab_feed --mode fixture --journal /var/lib/qbt-lab/capture.sqlite3 --prompt /var/lib/qbt-lab/prompt.txt
```

The timer below runs each minute at second 15, with no overlapping starts
for the same oneshot unit. This gives a live feed a chance to finalize and
allows recovery from brief feed outages without waiting a whole hour.
Leave `Persistent=false`; missed intervals are judged by the actual UTC
receipt deadline rather than retroactively backfilled.

```ini
[Timer]
OnCalendar=*-*-* *:*:15 UTC
AccuracySec=1s
Persistent=false
Unit=qbt-lab-feed.service

[Install]
WantedBy=timers.target
```

Test the timer and audit in fixture mode before any authorized Kraken/model
experiment. With a distinct live journal, switch `--mode` and use the private
environment file only after confirming the budget, model availability, and
that credentials will outlast the **last receipt**, not merely the last bar's
open. Monitor the journal and stop the timer on terminal outcomes.
`waiting_for_close` intentionally exits 0. Nonzero exits remain visible
as failed service invocations in systemd; code 4 can clear on the next timer
tick. No catch-up run can silently consume an expired slot.

Save `lab_forward status`, `lab_collector audit`, and the service journal
(e.g. `journalctl -u qbt-lab-feed.service`) to independently controlled,
timestamped storage daily and at termination. `status` records
`expired_slot` and `expired_at` even if an outage prevented any model
attempt. A failed or incomplete experiment has diagnostic evidence, not
a replay ZIP: `lab_forward export` refuses incomplete captures. For a complete
run keep the status, audit, and deterministic ZIP together and replay using
the offline commands in the forward guide. Anchor the latest successful
`record_sha256`, or the registration digest if no slot has completed.
