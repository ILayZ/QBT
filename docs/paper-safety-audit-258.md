# Paper safety audit #258: disposition

Scope: the offline Python fixture, the PostgreSQL paper runtime, and the
private staging service. Local/integration evidence is not an unattended
broker soak. Keep #215 open until the dedicated paper-account soak passes.

| Finding | Disposition |
| --- | --- |
| #217-B1 | Scope correction. The Python scripted fixture is explicitly a bounded run from immutable local inputs with no paid calls. Rerun it from inputs. Incremental recorded simulation with `session.json` and resume exists in the separate Rust `qbt paper` command, not the Python fixture. Broker paper recovery instead uses the PostgreSQL journal, fenced outbox and reconciliation. |
| #217-B2 | Neither a local chain nor contiguous sequence numbers prove externally anchored integrity. Keep the existing journal formats and add SHA-256 verification against an independently held checkpoint for each. The PostgreSQL command includes the session, complete ordered prefix and UTC timestamps; additions after the checkpoint are allowed. The offline command verifies the exact supplied bytes before replay. |
| #218-B1 | Fixed in #257. The durable crash streak survives successful ticks and restarts, and a braked worker is unhealthy while reconciliation stays available. The Alpaca loop is intentionally a bounded manual command. A production supervisor and an actual paper soak are not part of this audit fix; keep that deployment gate in #215. |
| #218-S1 | The operator pause/resume command journals the actor and uses the existing session lock without taking the execution lease; the same resume restrictions still apply. The operator transaction bounds lock/statement waits. |
| #218-S2 | Keep the session row lock across irreversible venue requests. An independent heartbeat cannot acquire that same lock, so the real Alpaca transport now bounds caller wait across DNS, TLS and reads and reports fixed diagnostic categories without raw exceptions. An unresolved transport may still finish later; the write is ambiguous and never retried automatically. At most one unfinished transport runs per process. Stop or investigate rather than treating an expired lease as proof the venue did not act. |
| #218-S3 | Enforce one active order under the session fence in `queue()` (while preserving same-observation idempotency). |
| #218-S4 | Report a known unsent cancellation as skipped with the recorded reason, not queued/approved; report a queued-but-undispatched order as waiting and distinguish existing open, uncertain and terminal states. |
| #217-S1 | Use the optional external digest to reject an internally consistent rewrite; replay alone checks consistency, not provenance. |
| #217-S2 | Malformed JSONL encoding or syntax now raises the offline `InvalidInput` type. |
| #217-S3 | This is an intentional boundary: real paper acknowledgments and fills are authoritative inputs, not reproducible from the scripted simulator. Verify the durable journal prefix independently; do not treat fixture replay as broker replay. |
| #217-S4 | Cap the offline CLI bars, decisions and journal reads before parsing. |
| #243-1 | Require either read-only `--dry-run` or confirmation by repeating the exact client order ID. No credential lookup or venue call for a preview. |
| #243-2 | Derive `canceled_at` and `cancel_reason` from terminal evidence, not from an attempted cancel or duplicated state. Old missing evidence stays unknown; a broker-reported cancellation is labeled as such. Intent markers are not terminal proof; the supporting index is applied by the idempotent schema setup. |
| #243-3 | Emergency pause does not need the worker lease. Actual cancellation remains lease-fenced; wait for a bounded poll to finish or stop the continuous private fixture supervisor. Do not steal a worker lease or release an ambiguous reservation. |
| #243-4 | Bulk cancel is intentionally out. The existing single-order cancellation already targets the exact client order ID; no redundant alias is required. |

The journal checkpoint does not authenticate data before that checkpoint was
captured, and it does not attest venue state or evidence added afterward.
No real orders, keys, or trading infrastructure are needed to verify this patch.
