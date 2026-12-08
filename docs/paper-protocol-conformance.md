# Paper-order protocol conformance

The [advisory TLC check](paper-order-verification.md) explores every reachable
state of the bounded model. This separate CI test replays a small, curated,
[versioned trace corpus](../apps/agents/tests/fixtures/paper_protocol_traces_v1.json)
through the actual Python runtime, a disposable PostgreSQL instance and a
local fake venue. It is not a trace generator, a refinement proof, or a test
of a real broker. It does not configure branch protection.

## Trace correspondence

Each fixture step has an expected projection, in this order: order phase,
outstanding reservation flag, session pause, submit count for the single order,
fill quantity newly booked since the previous observation, and new relevant
journal event kinds. The adapter compares state from `PaperRuntime.status()`,
the actual reservation calculation, the persistent journal and fake-venue
submission records. It also checks that the order high-water fill matches the
session position. It does not compare event IDs, timestamps, epoch numbers
across sessions, money/quantity equivalence beyond this buy-only two-unit
example, or the database layout.

| Trace action | Runtime boundary | Model action or projection |
| --- | --- | --- |
| `claim`, `queue` | `claim()`, `queue()` under the session fence | `Claim`, `Queue` |
| `mark_pause_cancel_unsent` | Interleave pause after the first real `dispatch_one()` transaction commits; inspect state before returning to the second transaction | `Mark → Pause → CancelKnownUnsent`. The real row appears `uncertain` at the intermediate checkpoint; the model has a distinct private `marked` phase. |
| `crash_after_mark`, `crash_after_accept` | Raise between dispatch transactions, or have the fake venue accept then raise before an acknowledgement can be written | `Mark → CrashOrLoseLease`, or `Mark → Submit → VenueAccept → CrashOrLoseLease`. The process-local continuation is lost; the durable order and obligation survive. |
| `takeover`, `stale_dispatch` | Expire only the test lease via the PostgreSQL clock, claim the successor, and exercise the old worker's guard | Lease loss, then `Claim`; stale dispatch is a refusal, not an enabled model transition. |
| `lookup_missing`, `report` | Fake venue supplies a missing lookup or a trusted cumulative report to `reconcile()` | `MissingLookup`, `Report`. Filled orders project to `terminal`; duplicate or older nonterminal reports contribute zero new fill. |
| `resume`, `resume_refused`, `dispatch_blocked` | Operator resume or runtime refusal to authorize a submit | `Resume` where enabled; refusals are stuttering steps with no new submit or fill. |

The trace retains an accepted fake venue order while hiding one lookup, so
a missing lookup is never treated as proof the submit did not land. The
test does not clear an ambiguous reservation or mutate an order in SQL. It
forces lease expiry only to avoid sleeps, and the pause hook runs after the
real commit rather than mocking the transaction itself. Fake-venue reports
cannot place or cancel orders outside the test process.

The negative control changes one expected submit count from one to two
after a missing lookup, mirroring the weakened TLC retry condition. The
suite checks that this impossible expectation is rejected with a named
step and the observed transition history. A new counterexample should
be retained as a versioned regression; do not make a failing case pass by
loosening its expected projection without explaining the abstraction.

## Run locally

Point the test at a disposable database (test sessions are retained there):

```sh
QBT_AGENTS_TEST_DSN=postgresql://test@127.0.0.1/qbt_agents_test \
  python -m unittest apps.agents.tests.test_paper_protocol_conformance -v
```

The existing PostgreSQL execution step runs it in hosted CI. Without a DSN
the two conformance tests skip; ordinary offline tests do not connect.
