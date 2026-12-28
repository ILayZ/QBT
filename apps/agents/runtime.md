# Durable paper runtime

The runtime is a library for a single instrument and a dedicated simulated
account. It is separate from the existing offline fixture simulator and the QBT
platform database. It cannot place live trades on its own. Use a separate,
disposable PostgreSQL database for tests, not the existing QBT platform
database. The application environment needs Python 3.12 and
`psycopg[binary]` (the runtime does not import it for offline fixture commands).

```python
from decimal import Decimal
from apps.agents.runtime import PaperRuntime, SessionConfig

runtime = PaperRuntime("postgresql://qbt_agent@127.0.0.1/qbt_agents")
runtime.initialize()
runtime.create_session(
    "btc-demo",
    SessionConfig("BTC/USD", Decimal("1000"), Decimal("100"),
                  paper_account_id="dedicated-paper-account"),
)
lease = runtime.claim("btc-demo", "worker-a", ttl_seconds=30)
try:
    # Drive a trusted paper adapter with reconcile(), queue(), dispatch_one()
    # and renew the lease with heartbeat() before doing more work.
    # active_status() reads only queued, uncertain and open orders.
    print(runtime.active_status("btc-demo")["paused"])
finally:
    runtime.release(lease)
```

- A session pins its configuration. PostgreSQL prevents two configured
  sessions from sharing the same paper account identifier. Supply a verified
  identifier before external use. Cash and position start at configured cash
  and zero position; verify against the dedicated account before allowing
  submissions.
- Each observation can produce at most one journaled decision. `queue`
  accepts a fresh timestamp, observation and an already-sized fixed-precision
  limit order. It reserves worst-case buy cash or sell inventory across
  all queued and outstanding orders. A repeated identical observation and
  order returns the existing client order ID. `record_decision` journals
  HOLD or a policy rejection without reserving or enqueuing. Use
  `observation_seen` before invoking a model for a second time.
- The session row lock and monotonically increasing lease epoch fence
  workers. A durable dispatch marker precedes any call to the venue.
  Transport ambiguity, process death after remote acceptance, or a stale
  lease during the request cannot cause an automatic second submission.
  Reconcile by deterministic client ID. An ambiguous lookup (even missing)
  is not permission to resend. Reservation persists until a valid terminal
  snapshot. The venue adapter must use a bounded timeout short enough for
  the lease; calls hold the session lock to serialize pause and dispatch.
- Venue reports describe cumulative fills. Duplicate reports do not apply
  twice; older nonterminal reports cannot roll back fills. Conflicting
  quantities, identities, or execution beyond the order limit quarantine
  the session. Reconcile balances independently; mismatches pause
  submissions and require an exact matching snapshot and explicit operator
  resume. Hard venue mismatches stay quarantined for operator investigation.
  A valid returned account ID that differs from the configured paper-account
  pin latches `venue_mismatch`; missing/malformed identity or transport
  errors do not establish this mismatch. When a submission preflight proves
  this invocation never attempted POST, that order's reservation is released
  in the same fenced transaction as the quarantine. Mismatch during order
  lookup or cancellation never clears an outstanding reservation.
- `set_paused` is persistent and blocks new venue calls that create orders
  (already in-flight requests may resolve). To remove an existing order,
  separately call `cancel_order`; it will never submit a new order or
  liquidate positions. Cancellation uncertainty also requires reconciliation.
- Restart-then-pause brake (#218-B1): each abnormal worker run is counted
  in `agents_session.consecutive_failures` and journaled as `worker_failure`.
  Five consecutive failures pause an otherwise unpaused session with
  `repeated_failures`. An existing pause, including a balance or venue
  mismatch, keeps its reason and resume restrictions. An explicit successful
  resume clears the counter. A clean worker exit clears it only when
  unpaused; even a successful tick does not reset a worker's crash streak.
  A database advisory lock permits one supervised or polling worker per
  session, including between ticks. Normal execution leases still fence all
  order operations. If a worker dies before recording its exit, its running
  marker is counted by the next lock owner before that owner runs a tick.
  Clean stops and competing workers do not add failures. A run that only
  hit lease contention does not clear a prior streak. A database outage
  prevents new work if the worker cannot obtain or verify ownership. A
  crash before the running marker commits is not counted. The supervisor
  keeps its last pause through Docker restarts; Docker does not itself resume
  trading. A braked staging worker keeps reconciling and reports
  unhealthy until operator resume; an ordinary operator pause stays healthy.
  For bounded `paper_poll`, a run ending in tick failures records one
  durable failure even if its final streak is shorter than its per-run limit.
  The manual poll CLI upgrades an old dedicated schema before building clients.
- This slice excludes fees, transfers and outside activity from ledger
  accounting. Price/time semantics, strategy sizing, and market sessions
  belong to the supervisor and adapter. The balance check fails closed
  when their assumptions do not match the venue. Send only sanitized
  decision facts to this journal; do not include credentials or hidden
  model reasoning.

The PostgreSQL suite uses only a fake venue and intentionally leaves its test
sessions in the disposable database. Run it explicitly when a local PostgreSQL
is available:

```sh
QBT_AGENTS_TEST_DSN=postgresql://qbt_agent@127.0.0.1/qbt_agents_test \
  python -m unittest discover -s apps/agents/tests -p test_runtime.py -v
```

Without a DSN, only pure policy tests run. No real venue or paper credentials
are used by this test suite.

## Bounded control-path database waits

Polling, status and cancellation never wait on PostgreSQL without a bound
(#277). They reuse the operator pause/resume pattern: each transaction sets
a local `lock_timeout` of 10 seconds and `statement_timeout` of 15 seconds,
and connects with a 5-second `connect_timeout` unless the DSN sets its own.

| Path | Transaction | Row lock |
| --- | --- | --- |
| `status`, `active_status`, `order`, `order_status`, `observation_seen`, `journal` | read-only `REPEATABLE READ` snapshot | none |
| `claim`, `reconcile` (including the TTL cancel), `reconcile_balances` | bounded | session row |
| `operator_cancel_order` / `cancel_order` (both transactions) | bounded | session row |
| `operator_set_paused` (unchanged bounds) | bounded | session row |

Status reads take no row lock any more: one snapshot gives a consistent view
of the session and its orders, so status never queues behind a dispatch that
holds the session row across its venue request. Fenced writes still lock the
session row exactly as before, so lease fencing, pause/dispatch
serialization and monotonic reconciliation are unchanged. Dispatch, queueing,
decisions, model reservations, heartbeat, release and operator
reconcile/resolve keep their existing transactions. `journal()` (and so
`op journal`) is bounded the same way: an export that waits past the bounds
exits 3 and can be retried, for example with `--through-seq` to stop at a
recorded checkpoint.

A wait that runs out raises a `ControlPathUnavailable` subclass from
`apps.agents.runtime`, chained to the psycopg error:

| Exception | `reason` | `error_class` | Cause |
| --- | --- | --- | --- |
| `LockWaitTimeout` | `lock_timeout` | `DatabaseLockTimeout` | another transaction held the row past `lock_timeout` (`55P03`) |
| `StatementWaitTimeout` | `statement_timeout` | `DatabaseStatementTimeout` | a statement ran or waited past `statement_timeout` (`57014`) |
| `DatabaseUnavailable` | `connection_failed` | `DatabaseUnavailable` | connect failed, or the connection was lost or terminated mid-transaction |

All are `retryable`, and none is a `GuardError`: the request was not
declined, and successful completion was not confirmed. A lock or statement
timeout rolls back the failed transaction. A lost connection can leave the
commit outcome unknown; inspect durable state before retrying. For
cancellation, a failure in the second transaction can leave
the committed `cancel_marked` intent with `reconcile_needed` set and no
request sent; ordinary reconciliation resolves it, as after a crash at that
point. `paper_poll` reports them as transient tick failures and retries on
the next tick (a lock timeout counts as contention and does not trip the
restart brake); the operator CLI exits 3 (`no successful action confirmed`,
retry) instead of 2; the fake staging supervisor reports unhealthy and
retries on its next poll.

### Active orders and paged order history

Polling (`paper_poll.poll_once`, `cycle.run_cycle` and the fake staging
supervisor's poll loop) reads `active_status()`, whose `active_orders` holds
only queued, uncertain and open orders in the `status()["orders"]` row shape,
and looks up its own order with `order(session_id, client_id)` or
`order_status(session_id, client_id)`, which returns the session state and
that order (`order`) from one snapshot. None of them reads terminal history;
the supervisor's staging drill also checks its order by client ID. The
partial index `agents_order_active` (applied by `initialize()`) serves those
reads, the oldest-active-order age, `queue()`'s active-order and reservation
checks and the reconciliation scan, so their cost does not grow with terminal
history. Every query meant to use it names the active states as a literal
(`state IN ('queued','uncertain','open')`), never a bound parameter, so the
planner can prove the index predicate even for a generic prepared-statement
plan; the growth tests assert these plans, including under
`plan_cache_mode = force_generic_plan`. `status()` without arguments still
returns every order (the operator `status` command and supervisor `status`
action). For long histories, page with `status(session_id, limit=N,
after=cursor)` (1–1000 orders by client ID); the result adds `next_after`,
the cursor for the next page, or null on the last page, including a last page
that is exactly full (the query probes one row past the page). The operator command exposes it as
`op status --limit N [--after CLIENT_ORDER_ID]`. `op journal --through-seq`
now reads only events up to that sequence.

## Recover an order that was durably prepared but never authorized

Dispatch now commits a prepared order and its `dispatch_prepared` audit
event before committing a separate `dispatch_marked` authorization. Only
the invocation that commits authorization can send, after it rechecks the
lease, pause, order state, and observation age under the session lock. A
crash after preparation leaves the reserve intact. A worker that encounters
such an order pauses without a venue lookup; it does not retry the decision.

With the worker stopped or its lease released, inspect the status and
journal. Pause the session if necessary. Then use the dedicated operator
command with the same client order ID twice:

```sh
op() { python -m apps.agents.operator --session btc-demo --confirm-paper-only "$@"; }
op pause --operator incident-owner
op resolve-unsent CLIENT_ORDER_ID --operator incident-owner --confirm-unsent CLIENT_ORDER_ID
op status
```

This command uses no broker credentials or network calls to the broker. It
requires a paused session, a current lease, a prepared row with no fills or
venue ID, and a matching audit entry with no authorization or conflicting
evidence. It retains the canceled order and decision ID, releases its
reservation and records the operator and preparation sequence. It never
resumes the session. Review balances and resume explicitly if appropriate.

There is **no override** for a legacy uncertain row or a row with durable
authorization, even if the worker actually died before the request. A
missing broker order, elapsed time, and absence of an audit marker are not
proof that a request could never reach the broker. Keep the reservation and
use ordinary reconciliation. The worker's startup migration adds the
nullable dispatch stage without converting older rows into prepared orders.

## Paper operator commands

Use the PostgreSQL DSN of the dedicated agents database. The status command
reports the pause reason and the oldest active order's age in seconds. Age
uses the database clock and the durable queue timestamp for queued orders,
or the same dispatch marker as the TTL policy for dispatched orders.
Without that journal timestamp the age is unknown. It does not require broker
credentials. Pause and resume are audited and serialize with the session
transaction without claiming the worker lease. They may wait for one in-flight
venue request. The operator transaction has a 10-second lock timeout and
15-second statement timeout. A pause that cannot be confirmed exits 3 and
prints JSON with `action: "pause"`, `outcome: "unconfirmed"`, a retryable
reason (`lock_timeout`, `statement_timeout` or `connection_failed`), and no
`paused` flag. Run `op status` before retrying; the timeout does not mean
that the worker stopped submitting or that the session is definitely unpaused.
A successful pause is reported only after the transaction commits. The lock
timeout bounds waiting for the lock, not end-to-end command latency or the
completion of the venue call already in flight. In three disposable PostgreSQL
16.16 trials with a fake venue holding the lock, the operator received exit 3
after 10.006–10.011 seconds (maximum observed 10.011 seconds, not an SLA).
Status still reported unpaused while the fake venue was blocked. After the
venue completed, retrying pause committed one audit action without another
submission. Status, dry run and cancellation have bounded waits too (see
"Bounded control-path database waits"); status takes no row lock.
Confirmed cancellation still requires the order-execution lease;
wait for a bounded poll to release it, or stop a continuously leased staging
worker. Dry run needs neither a lease nor broker credentials. Status derives
`canceled_at` and `cancel_reason` from terminal evidence; missing evidence stays
null. A broker observation is labeled `venue_reported`, not attributed to an
operator merely because a cancel was attempted. `cancel_marked` and
`ttl_cancel` durably record intent before network I/O; neither can transition an
order to canceled. Only confirmed terminal evidence supplies the timestamp,
so a failed or unresolved request leaves both cancellation fields unset.
Known-unsent canceled orders are terminal locally and are not looked up later.
If the broker accepted a cancel but the worker died before committing the
confirmation, status deliberately keeps the order unresolved and the
cancellation fields unset. Reconciliation can verify the terminal result
and record the database observation time; it does not invent the broker's
cancellation time or send another cancel.

```sh
op() { python -m apps.agents.operator --session btc-demo --confirm-paper-only "$@"; }
op status
op status --limit 100   # page long histories; pass next_after as --after
op pause --operator incident-owner
op cancel CLIENT_ORDER_ID --operator incident-owner --dry-run
op cancel CLIENT_ORDER_ID --operator incident-owner --confirm-cancel CLIENT_ORDER_ID
op reconcile CLIENT_ORDER_ID --operator incident-owner
op resume --operator incident-owner
```

Cancel always targets exactly one client order ID; there is no bulk cancel.
Preview is informational, and execution re-reads state under a fenced lease.
A queued order is canceled locally; a dispatched open order additionally
requires the standard `QBT_ALPACA_PAPER_KEY` and `QBT_ALPACA_PAPER_SECRET` and
the account ID pinned in the session. A cancellation is journaled before I/O;
the JSON `outcome` distinguishes a confirmed `canceled` order, an
`already_terminal` no-op, or a terminal broker result observed
`terminal_during_cancel` (for example a fill). All exit 0. An
`unconfirmed` result exits 3: a missing or nonterminal broker result
is not proof of cancellation. Keep reconciling and
inspect the broker order before considering another manual cancellation.
Use `reconcile` to look up exactly one dispatched order by its original
client ID while the worker is stopped or has released its lease. It uses
the same pinned paper account and credentials as cancellation. It applies
only validated cumulative venue evidence, journals the operator and result,
and never submits, cancels (including TTL), or resumes. A confirmed terminal
order is normally a local no-op; explicitly resolved orders are an exception
as described below. An inconsistent terminal row still flagged for
reconciliation returns 3 without clearing the flag. Rechecking an open order
does perform another lookup, but the same cumulative fill is not booked twice.
A matching open or terminal report returns 0 unless cancellation remains
uncertain. A missing order or unavailable venue can pause the session and
returns 3 (`lookup_missing` or `lookup_unavailable`); unconfirmed evidence
also returns 3. Invalid use or lease contention returns 2. The bounded
lookup holds the session lock, so another worker or operator may have to
wait for it to finish.

For a prepared order, reconcile reports `known_unsent` (exit 3) without
releasing the reservation; use the separate resolution workflow above.
After resolution, an explicit reconcile of that same ID checks the pinned
paper account. A report with the exact resolved ID quarantines the session
without booking a fill, even if its other fields make it unusable as an
order snapshot. A missing ID or unavailable lookup is not confirmation.
Polling also checks at most one such ID per tick for 24 hours after
resolution, with at least 15 minutes between automatic lookups of the same
ID. These are operational sampling limits: a day covers same-day delayed
reports, and the per-ID cooldown avoids a broker lookup every tick.
Expiration is not evidence that no report exists. New resolutions come
first, then the least recently checked; outages or a backlog can leave
IDs unchecked. The cadence and check outcomes
(`resolved_unsent_watch`) are recorded in PostgreSQL and survive restart.
Active orders reconcile first. The bounded paper lookup holds the session
lock like normal reconciliation, but status remains a nonlocking read,
and lookup failures are journaled without aborting the tick.
An unexpected report returns a `venue_mismatch` pause in poll output, before
the policy or a new order can run. Once hard quarantined, the automatic
watch stops; explicit reconciliation remains available outside the watch
window. Missing and unavailable responses are not proof, do not
clear any quarantine, and never trigger a resubmit. This is supplementary
to dedicated-account balance checks, not a way to resolve ambiguous or
previously authorized submissions. On upgrades, install the watch's journal
indexes with the stopped-worker procedure below before restarting polling.

**Quarantine runbook.** An unexpected report on a resolved ID trips
`venue_mismatch`. Missing or contradictory local preparation evidence
instead returns `dispatch_evidence_mismatch` (exit 3) without contacting
the venue or releasing the reservation. Neither quarantine can be cleared
with `resume`, a subsequent missing lookup, or a passing balance check.

1. Keep the session paused and stop its worker. Save the session status,
   affected IDs, journal fingerprint (with its sequence number), and a
   database backup as incident evidence. Do not edit rows or the journal.
2. For a venue mismatch, verify the pinned paper account and compare the
   broker's order and fill history, balances, and positions with that
   evidence. For an evidence mismatch, investigate the row and journal
   against a trusted backup and externally saved fingerprint. Do not treat
   an absent broker report as proof that the order was never authorized.
3. There is no supported in-place recovery from either quarantine. Retain
   the old session and its evidence. Only after resolving the discrepancy
   and accounting for outstanding orders and fills should an operator
   provision a fresh session with a verified clean dedicated paper account
   and confirm starting balances and zero position before enabling its worker.

A 404, a missing open order and a waiting period do not prove a timed-out
submission will never appear. The order and its reservation stay unresolved
on that evidence. Do not edit the journal, release the reservation, or
replace the order. Recheck the broker and reconcile a verified report. If a
valid report resolves uncertainty, verify the dedicated account's balances
before explicitly resuming; the command does not lift pause or quarantine.

For a timed-out or legacy submission with neither valid local unsent proof
nor a matching venue report, record the case as unresolved and keep the
affected session paused. If corroboration never arrives, retain the session,
journal, and reservation as quarantine evidence. Do not treat silence or
retirement as reconciliation, substitute a new order, or reuse the affected
paper account without accounting for outstanding orders and fills.

**Model-spend incident evidence.** With only the paper database connection,
run:

```sh
python -m apps.agents.operator --session "$SESSION" --confirm-paper-only model-recovery-evidence --limit 100
```

Continue with `--after NEXT_AFTER` until `next_after` is null. Each page reports
the last journal sequence visible in its read-only snapshot
(`journal_through_seq`; 0 means no entries). Compare it across pages along
with `lease_epoch` and `paused`; restart the scan if they change. For a stable
inventory stop all session writers. This command does not freeze pages or
verify a digest. A nonzero sequence can identify the prefix for
`op journal --through-seq SEQ --expected-sha256 DIGEST` using an independently
retained digest for that exact prefix.

The report lists reservations with missing, unknown, unmatched, timeout or
overage evidence. It shows the observation, configuration, lease epoch,
reserved amount, reservation and receipt sequences and UTC timestamps, and
any persisted receipt status, request hash, token counts or estimated charge.
Null receipt fields are not proof that a call was never sent. This command
neither changes budget nor clears a latch or pause.

A configuration digest is not a provider-account identity, and a local
reservation is not a provider invoice. Keep the full reservation charged
against the session limit. Do not retry an orphan, replenish or rotate the
budget, or accept a receipt as applicable just because its configuration
matches. Audited continuation still requires verifiable account/request
identity, explicit authority for the remaining budget, separate handling
by lease epoch, and a fenced, idempotent settlement that cannot replay or
refund the original reservation.

If the worker observes a pause **before** its own venue submit in the second
dispatch transaction, it cancels that known-unsent order locally and records
`dispatch_unmarked`. It won't reuse that decision, and a fresh observation
after explicit resume can produce a new one. Process death or loss of lease
at that boundary is still ambiguous to the successor.

For orders from the paper decision cycle, queueing persists and journals the
earlier of the quote and closed-observation deadlines. Legacy orders without a
quote deadline still use the observation limit. Postgres rechecks freshness
at the dispatch fences; Alpaca rechecks at the POST boundary after account,
asset, market-clock, and any position preflights, inside the network worker.
Keep host and database clocks synchronized. If the adapter can confirm it
stopped before opening the POST, the fenced invocation records
`unsent_canceled` with `submission_deadline_expired`, releases the reserve, and
does not reuse the observation or client ID. This is not a request timeout:
once the HTTP transport opens the POST, any unconfirmed outcome (including a
timeout past the deadline) stays uncertain. A failure from one of the known
Alpaca submission reads (account, instrument, clock, or available position)
can also prove the submission never reached the POST. The same fenced
invocation records `unsent_canceled` with a fixed `venue_preflight_<stage>`
reason and releases the reservation only when the transaction commits. The
session may process a new observation, but never resends that decision.
Read failures outside submission and ordinary confirmed rejections keep their
existing handling. A crash, failed commit, or lost lease does not let a
successor infer that the adapter blocked the POST. A missing broker lookup,
including repeated 404s, is not clearance evidence for an authorized order.
A failed position read before the POST proves only that the current invocation
did not send; it does not resolve any earlier authorized order. Alert on
repeated `paper_submission_preflight_failed` worker warnings (the warning
includes only the fixed stage), or count journal `unsent_canceled` events
with `venue_preflight_<stage>` reasons. These events alone do not pause the
session; a green heartbeat does not establish venue read availability.
To roll back this version, stop the worker with the session paused, reconcile pending orders, and
leave it paused until the older freshness behavior has been reviewed.

To opt in to stale-order cancellation, set
`SessionConfig(..., max_open_order_age_seconds=900)` when creating a session.
The default leaves existing sessions and network behavior unchanged. An
unpaused reconciliation may cancel a confirmed open (including partially
filled) order once after its dispatch marker ages past the limit. Persistent
`ttl_cancel` evidence prevents automatic retry, including across restart. A fenced worker that
records it skipped the request without contacting the venue (because the
operator paused between marking and sending) may try after explicit resume.
No new decision is accepted while the order remains active. A failed or
nonterminal cancel keeps the reservation and pauses the worker pending
reconciliation; a valid terminal report accounts for any fills before freeing
the unfilled quantity. Resuming a paused session remains explicit.

## External journal checkpoints

`op journal` prints a SHA-256 digest and the last sequence included. Store
both outside PostgreSQL; later run
`op journal --through-seq SEQ --expected-sha256 DIGEST` to verify the same
prefix after further events have been appended. Sequence values are global
database identities and can have gaps across sessions or rollbacks; do not
infer deletion from them. Verification covers the versioned session ID,
ordered sequence, UTC timestamp, event kinds and payloads up to the selected
event. It does not certify later events, reconstruct a broker account, or
protect against tampering before the checkpoint was recorded.


On an existing dedicated database, schedule a maintenance window and stop
all paper workers and other journal writers for that database. Rerun
`PaperRuntime.initialize()` to apply the idempotent indexes without changing
session data. The non-concurrent index builds can block journal writes until
they finish; restart the workers only after initialization succeeds:

```sh
python -c 'import os; from apps.agents.runtime import PaperRuntime; PaperRuntime(os.environ["QBT_AGENTS_DSN"]).initialize()'
```

Staging startup already applies the schema. Without the new cancellation
index, the status result is unchanged but the journal query may cost more.
Without the `agents_order_active` index (#277), active-order reads return the
same rows but scan the session's whole order history.
For checkpoint verification, use the exact sequence returned when recording
the digest, not a nearby number or an event sequence from another session.
