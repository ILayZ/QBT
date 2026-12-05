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
    print(runtime.status("btc-demo")["paused"])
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
- `set_paused` is persistent and blocks new venue calls that create orders
  (already in-flight requests may resolve). To remove an existing order,
  separately call `cancel_order`; it will never submit a new order or
  liquidate positions. Cancellation uncertainty also requires reconciliation.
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
