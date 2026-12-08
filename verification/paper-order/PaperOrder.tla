------------------------------ MODULE PaperOrder ------------------------------
EXTENDS Integers

CONSTANTS Workers, EpochLimit, Size, AllowMissingRetry
VARIABLES lease, paused, order, venue, ledger
vars == <<lease, paused, order, venue, ledger>>

ASSUME /\ Workers = {"A", "B"}
       /\ EpochLimit \in Nat
       /\ Size \in Nat
       /\ AllowMissingRetry \in BOOLEAN

Active == {"queued", "marked", "in_flight", "uncertain", "open"}
Qty == 0..Size

Init ==
    /\ lease = [holder |-> "none", epoch |-> 0]
    /\ paused = FALSE
    /\ order = [phase |-> "empty", reserved |-> FALSE, markedBy |-> 0]
    /\ venue = [accepted |-> FALSE, attempts |-> 0, missing |-> FALSE, acceptedLate |-> FALSE, crashAfterAccept |-> FALSE]
    /\ ledger = [observed |-> 0, booked |-> 0, repeated |-> FALSE, older |-> FALSE]

Claim(w) ==
    /\ lease.holder = "none"
    /\ lease.epoch < EpochLimit
    /\ lease' = [holder |-> w, epoch |-> lease.epoch + 1]
    /\ UNCHANGED <<paused, order, venue, ledger>>

Owns(w, e) == lease.holder = w /\ lease.epoch = e

Queue(w, e) ==
    /\ Owns(w, e)
    /\ ~paused
    /\ order.phase = "empty"
    /\ order' = [order EXCEPT !.phase = "queued", !.reserved = TRUE]
    /\ UNCHANGED <<lease, paused, venue, ledger>>

Mark(w, e) ==
    /\ Owns(w, e)
    /\ ~paused
    /\ order.phase = "queued"
    /\ order' = [order EXCEPT !.phase = "marked", !.markedBy = e]
    /\ UNCHANGED <<lease, paused, venue, ledger>>

Submit(w, e) ==
    /\ Owns(w, e)
    /\ ~paused
    /\ order.phase = "marked" /\ order.markedBy = e
    /\ order' = [order EXCEPT !.phase = "in_flight"]
    /\ venue' = [venue EXCEPT !.attempts = @ + 1]
    /\ UNCHANGED <<lease, paused, ledger>>

Pause ==
    /\ ~paused
    /\ paused' = TRUE
    /\ UNCHANGED <<lease, order, venue, ledger>>

Resume ==
    /\ paused
    /\ order.phase \notin {"marked", "in_flight", "uncertain"}
    /\ paused' = FALSE
    /\ UNCHANGED <<lease, order, venue, ledger>>

CancelKnownUnsent(w, e) ==
    /\ Owns(w, e)
    /\ paused
    /\ order.phase = "marked" /\ order.markedBy = e
    /\ order' = [order EXCEPT !.phase = "canceled", !.reserved = FALSE]
    /\ UNCHANGED <<lease, paused, venue, ledger>>

CrashOrLoseLease ==
    /\ lease.holder # "none"
    /\ lease' = [lease EXCEPT !.holder = "none"]
    /\ IF order.phase \in {"marked", "in_flight"}
       THEN order' = [order EXCEPT !.phase = "uncertain"]
       ELSE UNCHANGED order
    /\ venue' = [venue EXCEPT !.crashAfterAccept = @ \/
           (order.phase = "in_flight" /\ venue.accepted)]
    /\ UNCHANGED <<paused, ledger>>

Timeout(w, e) ==
    /\ Owns(w, e)
    /\ order.phase = "in_flight" /\ order.markedBy = e
    /\ order' = [order EXCEPT !.phase = "uncertain"]
    /\ paused' = TRUE
    /\ UNCHANGED <<lease, venue, ledger>>

VenueAccept ==
    /\ venue.attempts > 0
    /\ ~venue.accepted
    /\ venue' = [venue EXCEPT !.accepted = TRUE, !.acceptedLate = venue.missing]
    /\ UNCHANGED <<lease, paused, order, ledger>>

MissingLookup(w, e) ==
    /\ Owns(w, e)
    /\ order.phase = "uncertain"
    /\ ~venue.missing
    /\ venue' = [venue EXCEPT !.missing = TRUE]
    /\ IF AllowMissingRetry
       THEN /\ order' = [order EXCEPT !.phase = "queued"]
            /\ paused' = FALSE
       ELSE /\ UNCHANGED order
            /\ paused' = TRUE
    /\ UNCHANGED <<lease, ledger>>

Max(a, b) == IF a >= b THEN a ELSE b

Report(w, e, cumulative, terminal) ==
    /\ Owns(w, e)
    /\ venue.accepted
    /\ order.phase \in {"in_flight", "uncertain", "open"}
    /\ (terminal => cumulative >= ledger.observed)
    /\ ledger' = [observed |-> Max(ledger.observed, cumulative),
                   booked |-> ledger.booked + Max(0, cumulative - ledger.observed),
                   repeated |-> ledger.repeated \/ (cumulative = ledger.observed /\ cumulative > 0),
                   older |-> ledger.older \/ (cumulative < ledger.observed)]
    /\ order' = [order EXCEPT !.phase = IF terminal THEN "terminal" ELSE "open",
                              !.reserved = ~terminal]
    /\ UNCHANGED <<lease, paused, venue>>

Next ==
    \/ \E w \in Workers : Claim(w)
    \/ \E w \in Workers, e \in 1..EpochLimit :
        \/ Queue(w, e)
        \/ Mark(w, e)
        \/ Submit(w, e)
        \/ CancelKnownUnsent(w, e)
        \/ MissingLookup(w, e)
        \/ Timeout(w, e)
        \/ \E cumulative \in Qty, terminal \in BOOLEAN : Report(w, e, cumulative, terminal)
    \/ CrashOrLoseLease
    \/ VenueAccept
    \/ Pause
    \/ Resume

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ lease \in [holder : Workers \cup {"none"}, epoch : 0..EpochLimit]
    /\ paused \in BOOLEAN
    /\ order \in [phase : Active \cup {"empty", "canceled", "terminal"},
                   reserved : BOOLEAN, markedBy : 0..EpochLimit]
    /\ venue \in [accepted : BOOLEAN, attempts : Nat, missing : BOOLEAN, acceptedLate : BOOLEAN, crashAfterAccept : BOOLEAN]
    /\ ledger \in [observed : Qty, booked : Nat, repeated : BOOLEAN, older : BOOLEAN]

AtMostOneSubmit == venue.attempts <= 1

ReservationSafety ==
    /\ order.reserved = (order.phase \in Active)
    /\ (order.phase = "canceled" => venue.attempts = 0)

ExactlyOnceFillAccounting == ledger.booked = ledger.observed

WorkerWritesAreFenced ==
    [][\A w \in Workers, e \in 1..EpochLimit :
        (Queue(w, e) \/ Mark(w, e) \/ Submit(w, e) \/
         CancelKnownUnsent(w, e) \/ MissingLookup(w, e) \/ Timeout(w, e) \/
         (\E cumulative \in Qty, terminal \in BOOLEAN : Report(w, e, cumulative, terminal)))
            => Owns(w, e)]_vars

\* Time/epoch may advance after a send is authorized. Check fencing on
\* the transition that authorizes it, not the state after the request returns.
SendIsFenced ==
    [][venue'.attempts > venue.attempts =>
        /\ lease.holder \in Workers
        /\ order.markedBy = lease.epoch
        /\ order.phase = "marked"
        /\ ~paused]_vars

\* A missing lookup (including an eventual negative before late acceptance)
\* cannot reopen dispatch or drop the reservation.
MissingDoesNotAuthorize ==
    [][(~venue.missing /\ venue'.missing) =>
        /\ order.phase = "uncertain"
        /\ order'.phase = "uncertain"
        /\ order'.reserved
        /\ paused']_vars

\* Deliberately false invariants used only by the reachability checks.
NoTerminalWitness == ~(order.phase = "terminal" /\ ledger.booked = Size)
NoCrashWitness == ~venue.crashAfterAccept
NoMissingWitness == ~(order.phase = "uncertain" /\ venue.missing /\ order.reserved)
NoLateAcceptWitness == ~venue.acceptedLate
NoReportWitness == ~(ledger.repeated /\ ledger.older /\ ledger.booked > 0)

=============================================================================
