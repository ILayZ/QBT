# Paper order protocol: bounded model checking

This advisory check explores interleavings around one deterministic order
ID in the **paper-only** QBT runtime. It complements the existing fake-venue
and PostgreSQL tests rather than replacing them. Passing TLC checks the bounded TLA+
model, not the Python, SQL, venue, accounting amounts, or trading strategy.

## What is modeled

- Two competing workers, three monotonically increasing lease epochs, one
  order ID, and an order quantity of two abstract units. There are no clocks
  in this model: timeout and lease loss are nondeterministic events.
- `Queue` and `Mark` model the durable queued row and the committed
  `dispatch_marked` transaction. `marked` is a private distinction in the
  spec: the actual row is already `uncertain`. `Submit` atomically models
  the invocation's attempt at the venue-call boundary after authorization. It reads a valid token and unpaused state, and
  requires the epoch that wrote the marker. In the runtime, the session row
  lock serializes pause/takeover and this call; subsequent pause does not
  revoke an attempt already authorized.
- `CancelKnownUnsent` only applies within the marker-writing invocation's
  still-owned epoch, before it sends and after pause. It abstracts the
  `dispatch_unmarked` path. A crashed invocation loses this local knowledge;
  takeover must never infer non-delivery after authorization. Before that
  marker, a distinct persisted preparation stage can be resolved offline; this
  pre-authorization recovery is outside the TLA+ model and tested in PostgreSQL.
- `VenueAccept` can occur after lease loss or after a negative lookup.
  `CrashOrLoseLease` preserves the order's reservation on ambiguity; it does
  not itself synthesize an operator pause. `Timeout` and `MissingLookup`
  represent the runtime's fail-closed paths that do pause. A later trusted
  report can reconcile the order but does not automatically clear pause.
- Reports are valid same-order cumulative quantities. Nonterminal duplicates
  and old reports are allowed; terminal reports must not regress. The local
  ledger applies only the new delta and preserves the high-water mark;
  reports after terminal are abstracted as no-ops. The reservation is a
  Boolean abstraction of retaining the outstanding obligation, not a proof
  of exact cash, prices, fees, balances or shares. An untrustworthy report is
  outside this slice. TTL cancellation, multiple IDs, and broker identity
  verification are outside this model too.

`PaperOrder.cfg` enumerates the finite reachable state graph and checks
single-submit, fencing, reservation and cumulative-fill invariants plus
transition properties. No fairness or unconditional recovery claim is made:
an uncertain order may remain unresolved forever if the venue supplies no
trusted evidence. Finite sink states are therefore intentional. The asserted
fencing points model lease fencing and transaction boundaries; they do not
prove that PostgreSQL enforces them in implementation.

## Model-to-runtime map

These are correspondences to [the Python runtime](../apps/agents/runtime.py),
not conformance tests. The model omits SQL statement-level interleavings
inside each transaction:

| Model action | Runtime boundary or abstraction |
| --- | --- |
| `Claim` | `claim()` advances the session epoch; `_fence()` checks ownership, epoch and expiry on worker transactions. |
| `Queue` | `queue()` records a queued intent and reserves resources; amount and observation validation are abstracted away. |
| `Mark`, `Submit` | Commit the durable authorization `dispatch_marked`, then attempt `venue.submit()` under the session lock. The preceding preparation transaction has no TLA+ action. |
| `Pause`, `Resume` | `_set_paused()` paths; the model represents the outstanding ambiguity guard, not every quarantine or resume check. |
| `CancelKnownUnsent` | The paused-before-submit `dispatch_unmarked` branch in the same `dispatch_one()` invocation. |
| `CrashOrLoseLease`, `Timeout` | Loss of process-local ownership while the committed marker remains; or `VenueError` on submit and the `dispatch_uncertain` pause. No wall-clock durations or skew are modeled. |
| `VenueAccept`, `MissingLookup` | Remote acceptance can be delayed; the `reconcile()` missing/error branch retains the reservation and pauses. |
| `Report` | Trusted cumulative reports through `_apply()` / `_validated_fill()` during dispatch or reconciliation. Includes duplicate and older nonterminal reports, not a byte-level receipt parser. |

Bounds are two workers, three lease epochs, one order, quantities 0–2,
one distinct missing-lookup event (repeated equivalent misses are
collapsed), and no modeled wall clock. Safe mode has no retry action;
the separate weakened run permits a retry after the represented miss
to witness a second submit. The relevant absence of further states
is scoped to this abstraction, not a real-world cap on failures.

## Run locally (Java 11+, Bash and GNU coreutils)

```sh
curl -fLS --proto '=https' --proto-redir '=https' \
  https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar \
  -o /tmp/qbt-tla2tools.jar
bash verification/paper-order/check.sh /tmp/qbt-tla2tools.jar /tmp/qbt-paper-tlc
```

The runner validates the pinned SHA-256 before invoking TLC. The asset also
matches the upstream [v1.7.4 release checksum](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4).
CI downloads it in a separate step from the pinned release URL and checks the same
SHA-256 there before use, deleting the jar and failing on a mismatch. It then
runs the model checker without network
access, credentials, services or broker calls. The PR job has a 110-second
checking budget. It is intentionally not required by branch protection yet.

The baseline must exhaust the state queue with no violation. Five intentionally
false witness invariants must each produce a trace, confirming that a full fill,
crash after acceptance, missing lookup with retained reservation, late
acceptance, and duplicate/out-of-order reports are reachable. The separate
negative control enables an unsafe retry after a missing lookup and must yield
an `AtMostOneSubmit` counterexample with a second submission. The runner demands
TLC's invariant-violation exit code and the expected invariant name, so a tool
failure cannot count as a functioning negative control. Both successes and
counterexample traces appear in the GitHub Actions artifact.

Before making this check required, measure CI stability and replay a small set
of model traces against the real PostgreSQL/fake-venue implementation (see #251).
