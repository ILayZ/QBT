# Paper-order protocol conformance

The [advisory TLC check](paper-order-verification.md) explores every reachable
state of the bounded model. This separate CI test replays four hand-written
[conformance cases](../apps/agents/tests/fixtures/paper_protocol_traces_v1.json)
derived from model actions through the Python runtime, a disposable PostgreSQL
instance and a local fake venue. They are not generated or parsed from TLC
traces, a refinement proof, or a test of a real broker. The suite does not
change branch protection. The corpus pins SHA-256 digests of both
`PaperOrder.tla` and `PaperOrder.cfg`. A model or bound change fails the corpus
check until the cases have been reviewed and the pin deliberately refreshed.

## Observable projection

| Field | Runtime source | Comparison |
| --- | --- | --- |
| `phase` | `PaperRuntime.status()` order row | No row → `empty`; `queued`, `uncertain`, `open`, `canceled` retain their names; `filled` → `terminal`. The real row stays `uncertain` through the private model `marked` and `in_flight` phases. |
| `reserved` | Actual outstanding buy reserve from `_reservations()` | True iff buy reserve > 0, not a phase-derived flag. The model's `ReservationSafety` independently relates its obligation flag to active phases. This comparison does not prove exact cash amounts. |
| `paused`, `submits` | Session pause; fake venue submission records | Compare the pause bit and count attempts for the single client order ID. |
| `fill_delta` | Session position change between checkpoints | Compare the newly booked buy quantity and ensure the order's cumulative fill equals position. |
| `journal` | Persistent journal in sequence order | Compare every event kind since the previous checkpoint, in order, without a whitelist. Setup precedes the first checkpoint; no event IDs, timestamps, or payloads are compared. |

One session, one buy order of two units and up to two worker epochs in the
corpus are projections of the bounded single-order model (up to three epochs).
Multi-order and sell behavior do not have model counterparts here; they belong
in runtime tests or a future model extension. An operator pause between
marker and send is reproduced. An in-flight network call holds the real
session lock, so the abstract `Pause`/ `Resume` interleaving is not replayed
as a concurrent write inside the transaction. We check the timeout pause,
resume refusal during ambiguity and eventual manual resume after reconciliation.

## Trace correspondence

| Trace action | Runtime boundary | Model action or projection |
| --- | --- | --- |
| `claim`, `queue` | `claim()`, `queue()` under the session fence | `Claim`, `Queue` |
| `mark_pause_cancel_unsent` | Interleave pause after the real authorization transaction commits; inspect state before entering the send transaction | `Mark → Pause → CancelKnownUnsent`. The real row appears `uncertain` at the intermediate checkpoint; the model has a distinct private `marked` phase. |
| `crash_after_mark`, `crash_after_accept` | Raise between dispatch transactions, or have the fake venue accept then raise before an acknowledgement can be written | `Mark → CrashOrLoseLease`, or `Mark → Submit → VenueAccept → CrashOrLoseLease`. The process-local continuation is lost; the durable order and obligation survive. |
| `takeover`, `stale_dispatch` | Expire only the test lease via the PostgreSQL clock, claim the successor, and exercise the old worker's guard | Lease loss, then `Claim`; stale dispatch is a refusal, not an enabled model transition. |
| `timeout_before_accept`, `accept_late` | Fake submit times out before acceptance is visible, then accepts after a subsequent missing lookup | `Mark → Submit → Timeout → MissingLookup → VenueAccept`; no resend or released reservation. |
| `lookup_missing`, `report` | Fake venue supplies a missing lookup or a trusted cumulative report to `reconcile()` | `MissingLookup`, `Report`. Filled orders project to `terminal`; duplicate or older nonterminal reports contribute zero new fill. |
| `resume`, `resume_refused`, `dispatch_blocked` | Operator resume or runtime refusal to authorize a submit | `Resume` where enabled; refusals are stuttering steps with no new submit or fill. |

One case hides a lookup after acceptance; a separate case accepts after the
missing lookup. Absence is never treated as proof the submit did not land. The
corpus includes the preparation event in each exact journal expectation;
pre-authorization recovery is tested separately in the PostgreSQL runtime
suite because it has no counterpart in the TLA+ model. The conformance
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
the runtime conformance tests skip explicitly; the model-pin check still runs
offline.
