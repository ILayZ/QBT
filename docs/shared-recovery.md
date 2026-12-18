# Shared-service recovery and upgrade rehearsal

This is an operator procedure for a single-instance QBT pilot, not production
sign-off. The fixture runs against **disposable loopback PostgreSQL and S3
services**. Do not point it at a hosted service, even through a local port
forward. It creates temporary databases and buckets, deliberately removes and
corrupts a restored object, then cleans up those resources. Never pass production
credentials or copy real customer data into the fixture.

## Workload, ownership and recovery objectives

The release operator owns the change and records the last validated recovery
point, current/target image digest and CLI SHA-256. A second operator verifies
backup pairing, tenant isolation, and the decision to reopen writes. Use the
built-in sample first, then an isolated production-like synthetic workload. For
the latter record tenant count, largest datasets and artifacts, object count
and bytes, peak jobs, workers, restore concurrency, storage class and network
throughput. Label every result with the profile tested.

Proposed pilot targets; **not measured on hosted infrastructure**:

| Gate | Target and clock |
| --- | --- |
| Recovery point objective (RPO) | At most 24 h. Take a consistent backup pair every 12 h. Measure from the latest verified pair's UTC cutover watermark to incident declaration; a new pair is not recoverable until validated. |
| Recovery time objective (RTO) | At most 60 min, measured from incident declaration to a verified new submission, download and tenant isolation check on the restored service, including operator actions, provisioning and edge routing. |
| Upgrade lock | Abort on any individual lock wait over 5 s; record the actual lock-held/write-blocking interval and transaction duration on a pre-upgrade copy under representative contention. Agree a 30 s write-blocking budget before the pilot. |
| Retention | Keep encrypted, matching database dumps and object generations for 14 days initially. Align backup artifacts and lifecycle rules: no referenced generation may expire during the recoverable window. Validate lifecycle on the restored inventory, not only on individual bucket dates. |

Run the full-volume rehearsal three times and record worst RPO/RTO and lock
duration, not only component averages. Escalate a missed target; do not report
the local rehearsal as SLO evidence. The target retention is subject to data
rights/compliance approval and verified deletion behavior.

## Offline rehearsal and evidence

Use the repository-pinned platform dependencies, the same QBT CLI for API and
worker, and PostgreSQL utilities of the server major version. Set
`QBT_TEST_RESTORE_ADMIN_DSN`, `QBT_TEST_RESTORE_S3_ENDPOINT` and `QBT_BINARY` for
a newly provisioned throwaway database and bucket service, plus dummy scoped
fixture S3 credentials. When PostgreSQL tools run inside the fixture container,
set `QBT_TEST_PG_TOOLS_PREFIX` to the corresponding `docker exec -i …` prefix.

```sh
python apps/platform/check_paired_restore.py --evidence /path/to/new/recovery-evidence.json
```

The existing Compose CI paired-restore invocation runs the same checks without
writing the optional report. A passing report is written only after disposable
resource cleanup succeeds. Cleanup errors identify the generated resource and
fail the rehearsal without replacing an earlier check failure. The output
contains workload bytes/counts, CLI and
dataset hashes, dump/restore/object-copy timings, and actual API canaries:

- One dataset with two completed runs and five plus three downloadable
  artifacts. Both exact repeats use the pinned CLI SHA and reproduce all
  non-manifest artifact bytes; manifest metadata can differ between runs.
- A tenant that can read its own project cannot open another tenant's artifact
  directly or request its signed link. Signed-link checks are not a substitute
  for verified downloads: the service can sign a key without reading it.
- SQL-only restore, a missing referenced generation with an identical sibling,
  and same-length wrong bytes at the referenced key all return 503. Reinstating
  the correct generation restores the expected SHA-256. No legacy fallback is
  accepted for a missing object.
- A PostgreSQL advisory lock is deliberately held and observed blocking the
  migration runner on the restored schema. The reported injected wait and
  post-release transaction time prove serialization on the fixture only, not
  the DDL write-blocking time on hosted production-size data.

Archive the report with source revision and binary hash. For hosted rehearsal
also archive the approved backup-pair manifest and SLO worksheet. Do not put
secrets, DSNs, production keys, tenant names or signed URLs in evidence shared
outside the operator group.

## Change and recovery sequence

1. **Identify the exact build.** Record the service/worker digest, CLI SHA-256,
   PostgreSQL major and migration ledger. Verify release checksums independently
   before rolling out the candidate. A mutable tag is not a rollback identity.
2. **Freeze submissions and drain.** At ingress reject new mutations and keep
   old workers on their exact build until queued/running counts grouped by
   build are zero and existing uploads/publication transactions are closed.
   A queue blocked on an old build is an abort condition, not permission to
   rewrite job fingerprints or claim old jobs with incompatible workers. Stop
   all writers including retention and object collection; confirm quiescence.
3. **Pair and verify.** With writers stopped, capture `pg_dump -Fc` and a
   manifest of the exact referenced object keys/generations, lengths and
   SHA-256 checksums. Copy the object set to protected storage and verify each
   byte stream against the frozen manifest. Bind manifest/dump checksum,
   original CLI/image digest, schema state, UTC cutover and retention expiry
   under one backup ID. An incomplete pair is not a rollback point.
4. **Restore and rehearse migrations on a new target.** Restore the verified
   pair into an isolated database and private object bucket; use
   `pg_restore --no-owner --no-privileges` only with an explicit role
   reprovisioning plan. Reapply the documented role ownership and grants
   before booting shared runtime roles. If the opt-in role-separated profile
   from PR #309 is present, run its one-off migrator as the migrator role
   and use separate application/worker DSNs. Do not feed admin DSNs to either
   runtime. On an older release use the migration procedure for **that** exact
   image. Measure transaction time, blocking PIDs and old-build write latency
   on a pre-upgrade restored schema; capture evidence when limits abort.
5. **Canary before reopening.** Confirm expected schema and role grants,
   readiness, downloadable bytes, signed-link expiry, and separation across
   two synthetic tenant accounts. Submit a controlled canary, compare worker
   reported build against the verified CLI SHA, and repeat; verify expected
   artifact checksums. Reopen traffic only with a complete successful paired
   recovery and candidate canary.
6. **Rollback by digest.** Freeze ingress and stop candidate writers. Point the
   previous API/worker digest at an isolated restored **pre-upgrade pair**, not
   the newly migrated database or an object set from a different watermark.
   Be explicit about loss of writes beyond that point and reconcile externally
   before resuming. Verify the old build, schema, role grants and canaries
   before switching routes. Keep the failed target quarantined for diagnosis.
   A forward-compatible rollback without restore requires documented,
   independently tested schema/data compatibility; do not assume it.

## Hosted sign-off still required

Before real tenants: document rights to use the market data, tenant
export/deletion and retention, encryption in transit and at rest (including
backup/key recovery), proxy TLS and private bucket access. Verify scoped
credentials, successful rotation and revocation, short-lived signed URLs,
access lifecycle, and incident/on-call ownership. Rehearse a full-volume
restore, pre-upgrade drain/migrations, downgrade by immutable digest, and a
fresh shared Compose deployment in the actual topology. None of the localhost
checks authorize deployment or prove hosted RPO/RTO, production performance,
or managed-service access control. Add HA when measured recovery/availability
cannot meet the agreed objectives with one instance; add SSO when tenant
policy requires centralized enrollment, audit and revocation.

## Worker drain and exact-repeat rollout preflight (#342, #341)

A graceful worker stop gives its active attempt at most
`QBT_WORKER_DRAIN_SECONDS` (default/maximum 20 s), without extending its
ordinary attempt timeout. Compose allows 35 s before forced termination, so
the worker has time to kill/reap its child, unwind publication, and close its
database pool. For other supervisors configure a termination grace of at
least 35 s and forward SIGTERM to the worker. Use a supervisor stop, not an
isolated signal that allows the restart policy to launch another worker.
An orderly SIGTERM stop, including during startup or while idle, exits with
status 0 rather than 143. During idle sleep (not database I/O), the worker
checks for stop requests between sleep slices of at most 100 ms, regardless of
its configured polling backoff. Status 75 means the drain deadline interrupted an
active attempt; check its fenced state and the warning before rolling over.

The worker does not start another claim after it sees SIGTERM. A claim
already underway may return a lease; that attempt is processed using only
the remaining drain budget. Startup, idle reconciliation and claim record
the stop without interrupting their database round trip. A stalled idle
reconciliation or claim is not covered by the active-attempt budget: the
external supervisor must enforce the 35 s stop grace. A deadline during
active work may interrupt publication; uncommitted work rolls back.
On the Linux service, the attempt alarm uses the earlier of the ordinary attempt
and drain deadlines. Per-operation database timeouts and the CLI kill timer are
additional limits, not extensions to that earlier deadline. Scratch-directory
cleanup runs with the attempt alarm disarmed so it cannot interrupt removal.
The supervisor grace still bounds stalled filesystem setup or cleanup.
Normal completion does not allocate another attempt. If the drain deadline
interrupts work, `drain_deadline_lease_left_to_expire` means recheck that
attempt: an ambiguous final commit may already have published; otherwise
leave its lease until expiry, then let a **same-build** worker claim it through
normal fencing and retry accounting. `lost_lease` means the old attempt no
longer owns the row; investigate its state and serving build, never reset
attempts or force the old child to resume. Keep at least one compatible
worker for each build with outstanding work. Do not stop a fleet merely
because some workers drained.

After freezing admissions and confirming in-flight submissions are closed,
check the primary PostgreSQL database using the scoped operator path:

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SELECT build, state, count(*) AS jobs
  FROM qbt_runs
  WHERE state IN ('queued', 'running')
  GROUP BY build, state
  ORDER BY build, state;
COMMIT;
```

Any returned row (including expired-but-unreconciled running work), query
error, or unknown writer is a **no-go**. An empty snapshot alone does not
prove that writes are frozen. Recheck under the freeze immediately before
retiring a digest and after rollback before reopening.

In the disposable shared topology, record prior and candidate image digests
and corresponding runtime CLI SHA-256 values. Record where the platform-specific images
are retained and their expiry; retain required datasets, manifests, saved specs, and
output checksums for the same supported replay window. Rehearse:

1. Queue synthetic work for both builds under a representative workload.
   Freeze admissions, then stop one worker during a CLI run and another
   during publication. Record lease/attempt transitions and expected per-build
   counts. Demonstrate bounded exit, no duplicate publication, and clean
   same-build recovery after lease expiry. Abort if any build cannot drain;
   leave compatible workers running and show no `build_unavailable` failures.
2. Run the prior manifest and original dataset in the **prior** verified
   platform image, isolated from the live queue, and verify expected replay
   artifact checksums. Then make the original artifact or required input
   unavailable and verify that replay fails closed rather than using the
   candidate binary. Semantics versions cannot authorize substitution.
3. Rehearse rollback using the prior image and verified recovery pair. Repeat
   the per-build query and canaries before unfreezing. Archive redacted
   timestamps, digests/hashes, and outcomes; no credentials or tenant data.

This checklist and automated worker tests do not provide a hosted rollout
gate, a maintained historical image catalog, or a successful old-digest/rollback
drill. Keep #341 open until those are exercised in the deployment topology.
