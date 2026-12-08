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
  the second `dispatch_one` transaction's authorization and the attempt at
  the venue-call boundary. It reads a valid token and unpaused state, and
  requires the epoch that wrote the marker. In the runtime, the session row
  lock serializes pause/takeover and this call; subsequent pause does not
  revoke an attempt already authorized.
- `CancelKnownUnsent` only applies within the marker-writing invocation's
  still-owned epoch, before it sends and after pause. It abstracts the
  `dispatch_unmarked` path. A crashed invocation loses this local knowledge;
  takeover must never infer non-delivery from the journal marker alone.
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

## Run locally (Java 11+, Bash and GNU coreutils)

```sh
curl -fLS --proto '=https' --proto-redir '=https' \
  https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar \
  -o /tmp/qbt-tla2tools.jar
bash verification/paper-order/check.sh /tmp/qbt-tla2tools.jar /tmp/qbt-paper-tlc
```

The runner validates the pinned SHA-256 before invoking TLC. The asset also
matches the upstream [v1.7.4 release checksum](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4).
CI downloads it in a separate step, then runs the model checker without network
access, credentials, services or broker calls. The PR job has a 110-second
checking budget; it is not configured as a required check.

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
