# Local strategy testing service

Run the API, one worker, and PostgreSQL 16 on the same trusted host. With Docker Engine 28 or later (or a current Docker Desktop) and the Docker Compose v2 plugin, run this from the repository root.

```bash
docker compose up --build --wait
```

The first build compiles the Rust release CLI and may take several minutes. The API and worker share the resulting image and use the same read-only CLI. Compose waits for PostgreSQL to accept connections and for the API to finish initializing the schema and answer `GET /healthz`. The worker starts after the API becomes healthy. Use `docker compose ps` and `docker compose logs -f api worker postgres` to check the services.

HTTP is published on `127.0.0.1:8765`. Set `QBT_PORT` before starting the stack to use another host port. PostgreSQL has an internal network and no published port. By default, the workspace uses one trusted local project. The default database password is for local development. To set your own, set `QBT_DB_PASSWORD` to a URL-safe value before the volume is created and keep using that setting on subsequent starts. Changing the setting alone does not alter an existing PostgreSQL role.

The worker executes one simulation at a time with two CPUs, 1 GiB of memory, and 128 MiB of temporary storage. By default each claimed attempt has five minutes for loading, execution and artifact publication. The API runs one process on one CPU with a 512 MiB memory limit and a Uvicorn concurrency limit of 32. PostgreSQL has one CPU, 512 MiB of memory, and at most 64 connections. Dataset, run, and artifact tables share the `qbt_postgres-data` volume. Plan disk space for the build cache, database, and backups.

Open http://127.0.0.1:8765 in a browser to upload CSV or Parquet data or select a saved dataset, choose a strategy or compare all five, and download results. Open a previous result from Run history or bookmark its URL. History includes runs submitted directly through the API. Use `GET /v1/runs?limit=20` to list recent runs and pass the returned `next` ID as `before` for the following page. The form loads the running build’s strategy catalog from `GET /v1/run-options` and shows the fields for the selected strategy. Comparison shows all available strategy fields. The endpoint includes the existing JSON Schema and a `strategy_catalog` entry identical to `qbt strategies --json`. Strategy IDs and aliases are case-insensitive. Fixed algorithm settings are listed in `fixed_parameters`.

The run-options `strategy_catalog` includes `rule_document`, which describes the `qbt.rule/1` schema, operators, indicators, and limits. Submit a document in run options as `{"strategy":"UserRule","rule":{...}}`; documents are limited to 64 KiB and validated by the engine. `POST /v1/rules/validate?project=<id>` accepts a rule document and returns `valid`, field-level `errors`, and `warm_up` without creating a run. Invalid rule logic, including a missing or unsupported `schema`, returns HTTP 200 with `valid: false` from this endpoint; payloads over 64 KiB return HTTP 413. Run submissions return HTTP 422 with validation locations under `options.rule`. Legacy bar-rule JSON remains supported.

In a second shell, upload the sample and submit a comparison. These examples use jq.

```bash
base=http://127.0.0.1:8765
dataset=$(curl -fsS -H 'Content-Type: text/csv' --data-binary @data/sample_btc_1h.csv "$base/v1/datasets?symbol=BTC&quote_currency=USD" | jq -r .id)
run=$(curl -fsS -H 'Content-Type: application/json' -d "$(jq -nc --arg id "$dataset" '{dataset:$id,options:{strategy:"all",capital:1800,order_amount:10,daily_limit:10}}')" "$base/v1/runs" | jq -r .id)
curl -fsS "$base/v1/runs/$run" | jq
# After state becomes succeeded:
curl -fsS "$base/v1/runs/$run/artifacts/report.html" -o report.html
curl -fsS "$base/v1/runs/$run/artifacts/orders.csv" -o orders.csv
curl -fsS "$base/v1/runs/$run/artifacts/manifest.json" -o manifest.json
```

Interactive endpoint documentation is at `/docs`. Send raw data up to 8 MiB to `POST /v1/datasets` with `Content-Type: text/csv` or `application/vnd.apache.parquet`. QBT detects and validates consecutive bars for one symbol at intervals of 1m, 5m, 15m, 30m, 1h, 4h or 1d. A single bar defaults to 1h. Invalid data returns HTTP 422 with a diagnostic. Failed simulations expose their errors through the run status endpoint.

The catalog uses the SHA-256 of the uploaded bytes as the dataset ID. Uploading the same bytes to the same project returns the existing ID. Changing the bytes creates a new entry. Optional `symbol` and `quote_currency` query parameters can fill missing metadata. Changing a recorded value for the same ID within a project returns HTTP 409. Values must start with an ASCII letter or digit and may include periods, underscores, colons, slashes and hyphens, up to 64 characters.

Use `GET /v1/datasets` to list saved datasets and `GET /v1/datasets/{id}` for one entry. The response includes format, symbol, quote currency, validation schema version, timeframe, row count, inclusive UTC start and end, and `source`. An ordinary upload has `source: null` until an operator imports the same bytes from Binance. Datasets saved before validation have null validation fields and their IDs remain usable. Reuploading their original bytes records validation metadata if the bars pass.

To retry a submission safely, send an optional `Idempotency-Key` header with `POST /v1/runs`. Use one case-sensitive key of 1 to 128 visible ASCII characters without commas, such as a UUID. The key applies within the selected project. A retry with the same dataset ID and validated options, including defaults, returns HTTP 202 with the original run ID and its current state, even after completion. Reusing a key with a different dataset or options returns HTTP 409. Each request without the header creates a new run. Keys are retained with their runs.

For validated datasets, submission resolves the CLI manifest before returning 202. Run details expose `resolved_spec` with its schema version, binary SHA-256, dataset metadata at submission, and engine manifest. The worker replays that manifest against the saved bytes. Repeating the original validated request with the same key returns its existing run even if defaults changed, provided the request still passes validation.

Send the same request body and credentials to `POST /v1/runs/validate` to resolve the specification without creating a run or consuming a quota slot. It returns HTTP 200 with `valid: true` and `resolved_spec` in the same format as run details. Valid submissions against legacy datasets can return a null snapshot. The [local MCP server](../mcp/README.md) exposes validation, submission, polling, cancellation, and artifact reads to MCP clients.

Use **Repeat exactly** or `POST /v1/runs/{id}/repeat` to enqueue a new run with the original snapshot. A different active build or missing snapshot returns 409. **Edit a copy** loads the saved options into the current form for a new submission. You can also submit a copy with a top-level `origin_run_id` from the same project. The origin is part of the idempotent request. Run details and history expose `origin_run_id` and `origin_kind` for new copies and repeats. Historical jobs and submissions against unvalidated legacy datasets use the original execution path and expose a null snapshot. Reupload the dataset to validate it before creating a new reproducible run.

The default deployment stores inputs, job state and artifacts together in PostgreSQL. Workers claim jobs for their binary's SHA-256. Keep the binary immutable while either process runs and restart both when upgrading. While the CLI is running, the worker renews its lease every second. Another worker of the same build can reclaim the job after the lease expires. Three expired attempts mark a job failed. On Linux, the kernel also stops the CLI subprocess if the worker dies abruptly. Only the current attempt with an active lease can publish, and all artifacts become visible in one transaction. The API supports single, comparison and fixed-parameter walk-forward runs. An optional private S3-compatible bucket can hold dataset and artifact bytes.

Choose **Walk-forward** under Evaluation, or submit one strategy and a top-level `"windows": {"train_months": 1, "test_months": 2, "step_months": 1}` with the usual dataset and options. The API requires a validated dataset covering at least one complete window. The worker replays the saved manifest and publishes the HTML report, window metrics in `summary.json`, and replay manifest. The results table shows inclusive UTC test boundaries. Each row starts with fresh capital, budget and indicators. The aggregate return is the arithmetic mean of those independent returns. Use exact repeat, editable copy, cancellation and history as for other runs.

### Parameter search

Choose **Parameter search** under Evaluation and select one built-in strategy on a validated dataset. A search saves ranked trials in `search.json` and an HTML heatmap. History, editable copy, exact repeat, cancellation and project quotas work as with other runs. Exact repeat uses the same saved spec and binary.

```bash
curl -fsS http://127.0.0.1:8765/v1/runs \
  -H 'Content-Type: application/json' -H 'X-QBT-Request: 1' \
  --data '{
    "dataset": "YOUR_VALIDATED_DATASET_SHA256",
    "options": {"strategy": "MomentumSMA", "capital": 1800},
    "search": {
      "space": [{"id": "lookback", "values": [10, 20]}, {"id": "buy_threshold", "values": [0.01, 0.02]}],
      "method": {"grid": {}},
      "objective": {"metric": "sharpe_ratio", "direction": "maximize"}
    }
  }'
```

For seeded sampling replace the method with `{"random":{"seed":7,"samples":4}}`. To pin a tunable parameter outside the searched dimensions, use `options.params`. The operator can set `QBT_MAX_SEARCH_TRIALS` (default 200): the candidate count, requested maximum, and sample count may not exceed this limit. Searches do not combine with walk-forward.


The workspace polls run status once a second while the selected run is queued or running. `GET /v1/runs/{id}` includes:

| Field | Meaning |
| --- | --- |
| `progress.stage` | `queued`, `loading`, `running`, `simulating`, `rendering`, `publishing`, `retrying`, `published`, `failed`, or `cancelled` |
| `progress.unit`, `completed`, `total` | Measured simulation counts. Single runs count bars, comparisons count portfolios including benchmarks, and walk-forward runs count test windows, and searches count completed trials. The three fields are null during stages without measured progress. |
| `attempt` | Zero until first claim. Increases when a worker takes over an expired attempt. |
| `queue_seconds` | Time from submission to first claim, or elapsed wait while queued. Cancelling a queued run freezes its wait. |
| `execution_seconds` | Elapsed time for the current or final attempt, starting at claim and ending at publication, failure, cancellation or lease expiry. |
| `error_class` | Null in normal operation. Possible values are `lease_expired`, `build_unavailable` (a queued run whose build no live worker serves), `retry_limit`, `engine_error`, `execution_timeout`, `worker_io`, and `publication`. The existing `error` field includes any available diagnostic. |

Timing fields can be null on runs created before progress tracking. An expired lease moves the display to `retrying` while the run state stays `running`. Claiming a replacement clears the previous attempt's measured progress. A short run can finish between polls. The worker samples the CLI's latest progress snapshot on its existing heartbeat and only the current attempt can save it. `published` appears once the artifact transaction commits.

The worker accepts these environment variables, in seconds.

| Variable | Default | Purpose |
| --- | ---: | --- |
| `QBT_WORKER_LEASE_SECONDS` | 30 | Time a claim remains valid after its last renewal |
| `QBT_WORKER_HEARTBEAT_SECONDS` | 1 | Interval for renewing the lease and detecting cancellation |
| `QBT_WORKER_TIMEOUT_SECONDS` | 300 | Whole-attempt wall-clock budget after claim: dataset loading, CLI and publication |
| `QBT_WORKER_IDLE_MAX_SECONDS` | 2 | Longest sleep between polls while idle; polling starts at 0.5 and doubles. Must be at least 0.5 |

Use a heartbeat shorter than the lease. Increase the timeout for simulations that need more than five minutes. For Compose, set these variables in the shell or the project's `.env` file before starting the stack.

The API and worker each start one PostgreSQL connection pool per process; command-line maintenance still opens a short-lived connection. The worker keeps its idle backoff but reuses an existing connection for polls. Set these variables on the relevant API or worker service (use a Compose override when deploying with Compose):

| Variable | Default | Purpose |
| --- | ---: | --- |
| `QBT_DB_POOL_MIN` | 1 | Connections kept open per process; at least 1 and no higher than the maximum. |
| `QBT_DB_POOL_MAX` | API: 8, worker: 2 | Maximum pooled connections per process, up to 64. Workers need at least 2: artifact publication can hold one while renewing a lease on the other. |
| `QBT_DB_POOL_WAIT_SECONDS` | 2 | Maximum wait to borrow a connection, greater than 0 and at most 30 seconds. API requests return HTTP 503 on exhaustion. This does not impose a statement timeout on application queries. |

Set PostgreSQL `max_connections` above the sum of pool maxima across API processes and workers, with headroom for administration, migrations, other applications, and PostgreSQL's reserved slots. With one API process and N workers, the defaults reserve capacity for up to `8 + 2*N` application connections; the total grows if you run more API processes. PostgreSQL/driver connection establishment has a separate timeout. Existing leases still expire normally if a database interruption prevents renewal.

The Linux worker interrupts synchronous I/O when the attempt budget expires, including a storage response that keeps sending bytes inside its per-read timeout. Where POSIX interval timers are unavailable, synchronous I/O can run past the attempt budget until control returns; individual backend timeouts and the CLI kill timer still apply. PostgreSQL checkouts and SQL statements also use the remaining budget. A timed-out worker tries a separate, fenced failure-status update for at most two more seconds; if that cannot be recorded, the lease expires normally. A successful transaction that already committed wins a race with the deadline. Otherwise publication rolls back, and a replacement attempt, if eligible, reruns the simulation rather than reusing staged files. The worker does not renew during a single object transfer: the current lease must still hold at the next renewal or final publication check. Choose a lease that accommodates a normal transfer, rather than assuming the five-minute attempt budget extends the lease.

In shared mode, the API enforces per-project storage and active-run quotas. Set these environment variables on the API service to override the defaults. Unset variables leave local (single-user) mode unchanged; explicitly set limits also apply in local mode. Values are non-negative integers.

For Compose, add the desired values under the API service in a `compose.override.yaml` file. Omit any setting you do not want to override:

```yaml
services:
  api:
    environment:
      QBT_MAX_DATASETS_PER_PROJECT: "100"
      QBT_MAX_DATASET_BYTES_PER_PROJECT: "1073741824"
      QBT_MAX_ACTIVE_RUNS_PER_PROJECT: "10"
```

| Variable | Shared-mode default | Purpose |
| --- | ---: | --- |
| `QBT_MAX_DATASETS_PER_PROJECT` | 100 | Maximum number of distinct stored datasets per project. A new upload over this limit returns HTTP 409. |
| `QBT_MAX_DATASET_BYTES_PER_PROJECT` | 1073741824 | Maximum total stored dataset bytes per project (1 GiB). A new upload over this limit returns HTTP 413. |
| `QBT_MAX_ACTIVE_RUNS_PER_PROJECT` | 10 | Maximum queued and running runs per project. New submissions and repeats over this limit return HTTP 429. |
| `QBT_API_CLI_CONCURRENCY` | 2 | Maximum concurrent `qbt` processes in the API for validation and submission. A request waiting 5 seconds for a slot returns HTTP 503 with `Retry-After: 5`. Must be a positive integer. |

Reuploading an existing dataset and retrying an existing run with its `Idempotency-Key` remain successful at the limit. Quota checks and writes are serialized per project in PostgreSQL, so concurrent requests cannot exceed a configured limit.

Use **Cancel run** in the workspace or `POST /v1/runs/{id}/cancel` to cancel a queued or running job. A successful cancellation immediately revokes the attempt and prevents artifact publication. The worker checks ownership at each heartbeat during execution. Repeating a cancellation succeeds. If completion won the race, the API returns HTTP 409 and preserves the result.

## Project access

Local mode requires no credentials and keeps the existing URLs. Requests that write data must include `X-QBT-Request: 1` in both modes. Local mode also rejects requests whose `Host` is not listed in `QBT_ALLOWED_HOSTS` (default `127.0.0.1,localhost,[::1]`) with HTTP 400; add your hostname there when you reach the API through another name. The schema upgrade assigns existing datasets and runs to the reserved **Local** project in one transaction, keeping their IDs, links, idempotency keys, options, saved manifests, windows and artifact bytes. The CLI build requirement for an exact repeat still applies.

Shared mode uses HTTP Basic authentication with an account UUID as the username and an operator-issued token as the password. `GET /v1/projects` returns the account's project IDs and roles. Add `?project=<id>` to dataset, run and membership requests. Run details return artifact URLs with the project already selected. Include `X-QBT-Request: 1` on requests that write data. The workspace handles project selection and this write header automatically. Authentication is required by the shared workspace and private APIs. `/healthz`, `/v1/run-options` and the API schema expose service and catalog information publicly.

| Resource and action within the selected project | Owner | Member | Account outside project |
| --- | --- | --- | --- |
| List, read and upload datasets | Allowed | Allowed | 404 |
| Submit runs or retry by idempotency key | Allowed | Allowed | 404 |
| Read run status, options, history and history cursors | Allowed | Allowed | 404 |
| Cancel a run, repeat exactly or use Edit a copy | Allowed | Allowed | 404 |
| Download any published artifact | Allowed | Allowed | 404 |
| List members, grant membership or revoke membership | Allowed | 403 | 404 |

Invalid or missing shared credentials return 401. An omitted, malformed or duplicate project selector returns 422 on project-scoped routes. A known foreign resource ID or history cursor returns the same 404 as an unknown one. An owner can grant project membership to an existing account. Revocation applies to subsequent requests. Each project has one owner, whose access stays in place. The database verifies that every run references a dataset in its own project.

### Provision database roles for shared Compose

The local quickstart remains unchanged. Shared Compose uses four PostgreSQL
logins: `qbt_migrator` owns the QBT tables and runs schema upgrades when invoked;
`qbt_api` and `qbt_worker` get separate runtime grants; `qbt_maintenance` runs
account, retention, object and data-import commands. Neither application role
can create tables, change the schema, edit the migration ledger or assume the
migrator role. The API can read account token digests and manage memberships;
the worker cannot read account credentials. These are service roles, not
database-level tenant isolation: the API still enforces project access.

1. For existing data, [drain and back up](#upgrade) first. Rehearse on an
   isolated restore with its own PostgreSQL instance; scope this procedure to a
   dedicated platform database and instance. It creates cluster-wide role names
   once, revokes default public database privileges, and transfers ownership of
   existing QBT tables without moving rows or object references. It intentionally
   fails if any role already exists. The SQL rolls back on failure, including
   role creation. If provisioning succeeded but password setup was interrupted,
   resume password setup without rerunning the SQL. Do not drop existing roles
   to force provisioning. Do not apply it to a shared PostgreSQL cluster or to
   the separate paper-agent database.
2. With the API and worker stopped, build the image, start PostgreSQL and
   provision roles through the PostgreSQL admin. For the default Compose names:

   ```bash
   docker compose up -d --wait postgres
   docker compose build api
   docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U qbt -d qbt \
     < apps/platform/provision_shared_roles.sql
   docker compose exec postgres psql -X -U qbt -d qbt
   ```

   In the interactive psql session, run `\password qbt_migrator`,
   `\password qbt_api`, `\password qbt_worker`, and `\password qbt_maintenance`
   with different generated passwords, then `\q`. Do not use PostgreSQL host
   authentication `trust` for the deployment. Keep the bootstrap administrator
   and migrator credentials out of all long-running application containers.
3. Set `DATABASE_URL` in the operator shell from a private secret source to a
   `qbt_migrator` DSN (e.g. `postgresql://qbt_migrator:<encoded-password>@postgres/qbt`
   inside this Compose network). Apply migrations and exact role grants once,
   then unset the variable. Upgrades replace the three runtime/maintenance
   roles' direct table and column grants on managed QBT tables in the same
   transaction as schema migration. Do not edit those grants or grant onward
   access via a service role; the migrator does not change unrelated tables or
   role memberships:

   ```bash
   docker compose run --rm --no-deps -e DATABASE_URL api python apps/platform/migrate_shared_db.py
   unset DATABASE_URL
   ```

4. For a database without a Local owner, set `DATABASE_URL` to the
   `qbt_maintenance` DSN and use the one-off operator commands below.
   `create-account` prints an account ID and token once; deliver it privately.
   Reuse existing accounts and ownership for a database already in shared mode.

   ```bash
   docker compose run --rm --no-deps -e DATABASE_URL -e QBT_DB_SCHEMA_MODE=verify api \
     python apps/platform/manage_projects.py create-account
   docker compose run --rm --no-deps -e DATABASE_URL -e QBT_DB_SCHEMA_MODE=verify api \
     python apps/platform/manage_projects.py bootstrap-owner "$OWNER_ACCOUNT_ID"
   unset DATABASE_URL
   ```

   Use the same one-off role and schema setting for `rotate-token`,
   `create-project`, retention, object maintenance, and operator imports.
   When an operator command needs object storage, pass the trusted bucket
   settings and the operator's bucket credentials as well.
5. Before starting shared services, verify that a separately secured
   PostgreSQL administrator can log in and manage the dedicated cluster.
   Retire the bundled `qbt` bootstrap login using that administrator:
   `ALTER ROLE qbt NOLOGIN PASSWORD NULL;`. With services stopped, close any
   remaining sessions authenticated as `qbt` before proceeding. Keep the
   replacement administrator credential out of application containers, and
   restrict administrator access at the database network/authentication layer.
   This change persists in the volume. Do not rely on a Compose environment
   change to rotate an initialized database, and do not re-enable the old role
   as a fallback for API or worker access.
6. Set `QBT_SHARED_DB_INIT_PASSWORD` to a non-default generated value from
   private secrets. Startup refuses the bundled `qbt-local` value but does
   not measure password strength; generate a strong unique value. This
   password is passed to the PostgreSQL container only and used
   for empty-volume initialization; setting it does not change existing role
   attributes. Once the volume is initialized and `qbt` has been retired,
   discard the original initialization password. If retaining this Compose
   setup, supply a fresh non-default value for interpolation; the configured
   value remains visible to Docker administrators as container environment.
   Never use a substantive database password as an initialized-volume
   placeholder. Set `QBT_API_DATABASE_URL` and `QBT_WORKER_DATABASE_URL` from private secrets
   to the corresponding role DSNs and use this invocation on every shared start
   (do not fall back to base Compose). Never commit the secrets or share the
   output of `docker compose config` with resolved credentials.

   ```bash
   docker compose -f compose.yaml -f compose.shared.yaml up --wait
   ```

   API and worker start in schema-verification mode: they fail rather than
   applying migrations, accepting a newer schema, or accepting the wrong role.
   Both services refuse startup in verify mode while the bundled `qbt` role
   can log in or has a leftover connection. This is a startup check, not a
   continuous monitor. Never re-enable that role while shared services run.
   For an empty shared volume, first bring
   up only `postgres` with the shared override (also supply the two required
   DSN placeholders for Compose interpolation). Provision and migrate before
   starting API/worker; `qbt` is initially an administrator until step 5.
   An external orchestrator can configure the same settings on each service
   (`QBT_DB_SCHEMA_MODE=verify` and the separate `DATABASE_URL` values;
   also `QBT_SHARED_ACCESS=1` on API). Neither service needs a separate opt-in
   for this check in verify mode. Compose also sets
   `QBT_REQUIRE_BOOTSTRAP_NOLOGIN=1` on both as an explicit assertion that
   automatic schema migration is not allowed. The Local owner is still required; an
   existing owner also prevents accidental local-mode startup. Keep the API
   bound to loopback and terminate HTTPS at the reverse proxy. Preserve the
   `Authorization` header and project query parameter; use the same origin
   for the workspace and API.

Use the provision script only once per dedicated instance. To restore an
archive with `--no-owner --no-privileges` on a fresh instance, restore and
provision in this order: restore using the administrator, provision roles
against the **restored** database, set new role credentials, then run that
image's migrator to reapply runtime grants. Keep the paired bucket restore
procedure when using object storage. Do not grant bootstrap credentials to
services as a rollback. If the schema is unchanged, roll back to the last
tested least-privilege image/configuration; otherwise stop writes, restore
the pre-upgrade paired snapshot into an isolated instance, and verify that
version before switching traffic. Restoring a pre-upgrade snapshot does not
preserve writes after that backup.

Use the project's owner credentials to manage membership. Curl prompts for the token when only the account UUID is passed to `--user`.

```bash
curl -fsS --user "$OWNER_ACCOUNT_ID" "$base/v1/projects"
curl -fsS --user "$OWNER_ACCOUNT_ID" "$base/v1/project/members?project=$PROJECT_ID"
curl -fsS --user "$OWNER_ACCOUNT_ID" -X PUT -H 'X-QBT-Request: 1' \
  "$base/v1/project/members/$MEMBER_ACCOUNT_ID?project=$PROJECT_ID"
curl -fsS --user "$OWNER_ACCOUNT_ID" -X DELETE -H 'X-QBT-Request: 1' \
  "$base/v1/project/members/$MEMBER_ACCOUNT_ID?project=$PROJECT_ID"
```

`apps/platform/test_project_isolation.py` rehearses an upgrade from the pre-project schema on PostgreSQL and exercises two accounts and two projects. It checks the access rules, repeat of an existing walk-forward run, artifact bytes, key reuse across projects, and browser project selection and editable copies. Run it with the built release CLI, platform Python dependencies, Playwright, Chromium and a PostgreSQL `DATABASE_URL` whose account can create a temporary test database. The role lifecycle test is `apps/platform/test_shared_roles.py` and requires an administrator on a disposable PostgreSQL instance. `apps/platform/check_shared_compose.py` runs the shared Compose procedure above end to end against a Docker daemon, starting from local-mode data: it completes a local run, stops API and worker, provisions roles, migrates as `qbt_migrator`, bootstraps the owner as `qbt_maintenance`, starts `compose.shared.yaml` with only the API and worker DSNs, checks that the local run's artifacts are unchanged and owner-only, completes an authenticated run, and checks role refusals and denied DDL. It repeats bootstrap preflight and a
network authentication denial from both services on a separate fresh shared
volume; only the secondary verified-disposable project is cleaned up by the
script. CI runs it in the Compose workflow under a separate disposable project. It refuses the default `qbt` project and any project that already has containers or volumes; run it locally only with a fresh `COMPOSE_PROJECT_NAME` after building the image, and remove that project's volume afterwards.

## Import Binance spot candles

Operators can import hourly Binance spot candles into an existing project. Run the command with the platform Python dependencies, `DATABASE_URL`, and `QBT_BINARY` set as for the API. `QBT_BINARY` defaults to `target/release/qbt`. Use the deployment's shared access, quota, and object storage settings. In shared mode use the one-off maintenance DSN and schema setting rather than an application role. The command needs HTTPS access to `api.binance.com`.

```bash
python apps/platform/manage_market_data.py import \
  --project 00000000-0000-0000-0000-000000000001 \
  --symbol BTCUSDT --interval 1h \
  --start 2024-01-01T00:00:00Z --end 2024-02-01T00:00:00Z \
  --dataset-symbol BTC --quote-currency USDT
```

For Compose, run the same command with `docker compose exec -T api` before `python`. The example project ID selects the reserved Local project. The requested range includes `--start` and excludes `--end`. The command prints dataset JSON after validation and storage. Its `source` records the Binance symbol and interval, adapter and version, requested range, first and last candle times, row count, and CSV SHA-256. Identical CSV bytes in the same project reuse the dataset ID and preserve any recorded source. Failed imports leave the dataset catalog unchanged. Runs use the saved CSV bytes and can replay offline.

The test fixtures split five recorded hourly candles into overlapping pages. The conflict fixture changes the 02:00 close. [Recorded BTCUSDT candles](https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1h&startTime=1704067200000&endTime=1704081600000&limit=5)

## Private object storage

Set `QBT_OBJECT_BUCKET` on the API and worker to put new dataset and artifact bytes in a private S3-compatible bucket. Leave it unset for an installation that stores all bytes in PostgreSQL. For AWS S3, configure the bucket's region and credentials through the standard AWS SDK environment or credential chain. For another S3-compatible provider, set `QBT_OBJECT_ENDPOINT` to its trusted HTTP or HTTPS endpoint. Both processes must use the same bucket and endpoint. With Compose, use an override to set these variables and attach the worker to a network that can reach an external bucket. The default worker network is internal.

Create the bucket with public access blocked and give the API and worker permission to read and conditionally create objects in their database's `qbt/<namespace>/` prefix. The namespace UUID is stored in `qbt_object_namespace`. A separate maintenance identity can list and delete objects in that prefix for collection. Use a provider that supports S3 Signature Version 4, conditional `PutObject` with `If-None-Match: *`, and consistent reads after writes. Use HTTPS for externally reachable endpoints. Keep credentials in the deployment's secret store.

A dataset key includes the project UUID and dataset SHA-256. Artifact keys include the project, run and attempt UUIDs. Each upload has a new generation UUID, so retries and stale workers cannot replace another generation. QBT reads each object back and verifies its SHA-256 and byte length before linking it. A worker publishes all artifact references with the run's success state in one PostgreSQL transaction. That transaction checks the attempt token, lease expiry and cancellation state. If the backend is unavailable during publication, the lease expires and the worker can retry the run. A whole-attempt timeout rolls back unpublished references; incomplete or unlinked uploaded generations remain eligible for ordinary grace-period garbage collection. The per-key transaction locks are unchanged, so collection cannot delete an object while the worker is staging it.

The workspace and ordinary artifact URLs continue to download through the API. For an object-backed artifact, append `link=true` to its download URL to receive JSON with `url` and `expires_in`. In shared mode, keep the `project` selector and authenticate as usual. The API checks membership and the run's project before signing. The link is a bearer URL for one object and lasts up to 60 seconds. The client must be able to reach the configured object endpoint for a direct download. A completed historical run can still serve bytes from PostgreSQL until its artifacts are migrated.

Existing rows stay readable after enabling the bucket. Run the migration in batches, using the same bucket configuration as the app. The examples below use local Compose. In shared mode run these commands as one-off maintenance jobs with the `qbt_maintenance` DSN and `QBT_DB_SCHEMA_MODE=verify`, not inside the API or worker service. Each row switches to its object reference and drops its PostgreSQL copy in one transaction after readback verification. If the command stops, run it again to continue with the remaining rows. A run with zero migrated rows completes a pass over the eligible history.

```bash
docker compose exec -T worker python apps/platform/manage_objects.py migrate --limit 100
```

Run collection periodically as a maintenance command. The default 24-hour grace period gives abandoned objects time to settle after interrupted requests. Collection skips active uploads and rechecks live references under the per-key database lock. For dataset uploads, that lock stays on the same connection across staging and publication; the project quota lock is acquired only after object storage I/O finishes. Closing the connection releases the key lock on success or failure. Use an identity with `ListBucket` and `DeleteObject` for the namespace, and retain the database namespace when restoring a backup.

```bash
docker compose exec -T worker python apps/platform/manage_objects.py collect --grace-hours 24
```

Pair PostgreSQL backups with bucket backups or retained object versions. Retain the referenced object generations for at least as long as the database restore window. Exclude current object generations from age-based expiration. When restoring to a separate deployment, use a separate bucket copy. Pause collection during recovery and verify the restored database's referenced objects against their recorded sizes and hashes before resuming it.

## Retention

Back up the database before deleting run history: retention is permanent. The examples below are local-only. In shared mode use the same one-off maintenance role and schema setting as for object maintenance. Use `manage_retention.py` to preview or delete finished runs older than the selected number of days, optionally scoped to a project. After deletion, run `manage_objects.py collect` to remove unreferenced bucket objects. Scheduling with cron or systemd is up to the operator.

```bash
docker compose exec -T worker python apps/platform/manage_retention.py --older-than-days 90 --dry-run
docker compose exec -T worker python apps/platform/manage_retention.py --older-than-days 90 --project PROJECT_UUID
docker compose exec -T worker python apps/platform/manage_objects.py collect --grace-hours 24
```

## Stop, back up, and restore

`docker compose down` removes the containers and retains the PostgreSQL volume. Run the startup command again to resume. Keep the same Compose project name to reuse the volume.

To back up the live database, write a PostgreSQL custom-format dump to a new, private file. Keep a copy on a separate drive or host.

```bash
backup=$(mktemp qbt-backup.XXXXXXXX.dump)
if docker compose exec -T postgres pg_dump -U qbt -d qbt --format=custom > "$backup"; then
  printf '%s\n' "$backup"
else
  rm -- "$backup"
  exit 1
fi
```

Restore into a fresh database to validate the dump. Replace the example archive name and choose an unused database name. `createdb` must succeed before `pg_restore` runs.

```bash
backup=qbt-backup.ABCDEFGH.dump
restore_db=qbt_restore_check
docker compose exec -T postgres createdb -U qbt --template=template0 "$restore_db" &&
docker compose exec -T postgres pg_restore -U qbt -d "$restore_db" \
  --no-owner --no-privileges --single-transaction < "$backup" &&
docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U qbt -d "$restore_db" \
  -c 'SELECT count(*) FROM qbt_datasets;' \
  -c 'SELECT state, count(*) FROM qbt_runs GROUP BY state;' \
  -c 'SELECT count(*) FROM qbt_artifacts;'
```

Compare the restored counts against the expected snapshot before relying on a backup. The Compose workflow checks dataset and artifact hashes after restoring to a fresh database. To recover a deployment, restore into a fresh database as above, stop the API and worker, and set `DATABASE_URL` for both services in a Compose override to use the restored database. Keep the original database available until you verify the recovered deployment.

## Upgrade

Before upgrading QBT, stop the API with `docker compose stop api` to close submissions. Let the old worker finish queued and running jobs. For local Compose only, check for those jobs with:

```bash
docker compose exec -T postgres psql -U qbt -d qbt \
  -c "SELECT state, count(*) FROM qbt_runs WHERE state IN ('queued', 'running') GROUP BY state;"
```

Then stop the worker with `docker compose stop worker`, take a backup, and run the startup command from the new checkout under the same project name. Workers claim jobs for their exact CLI build, so incomplete jobs may need the previous image to finish. In local mode, both services apply the numbered schema migrations on startup in `migrations.py` that are not yet recorded in `qbt_schema_migrations`, under a PostgreSQL advisory lock, preserving existing runs. Migration 8 validates existing run states and builds the worker claim index with ordinary `CREATE INDEX` inside the migration transaction. Writes to `qbt_runs` wait until the transaction commits. For a release with schema changes, rehearse its upgrade on a restored copy and follow that release's migration instructions. Changing the PostgreSQL major version requires a separate database upgrade or dump and restore. In shared Compose, run the matching new image’s one-off `migrate_shared_db.py` against the backup rehearsal, then against the stopped deployment, before starting the new API and worker. Do not rerun role provisioning on an in-place upgrade.

For shared deployments, use the same read-only queue query through a verified,
separately secured PostgreSQL administrator, not the retired `qbt` login. Use
your normal shared Compose invocation, including the shared override.

**Required before restarting an existing shared deployment:** API and worker in
`QBT_DB_SCHEMA_MODE=verify` now refuse to start if the bundled `qbt` role can log
in or has a leftover session. This applies to custom orchestrators as well as
Compose. After draining and backing up, verify the alternative admin access;
then follow step 5 of [shared role provisioning](#provision-database-roles-for-shared-compose)
to retire the bootstrap login and close its remaining sessions. If it is
already retired and has no sessions, there is nothing to rotate or reprovision.
Do not start the new services until those checks pass. The local quickstart is
not affected.

For shared service, follow the [recovery rehearsal and digest rollback runbook](../../docs/shared-recovery.md).

## Dependencies

The image installs `requirements.lock`, which pins every package with hashes. Edit `requirements.txt`, then regenerate the lock on Linux with Python 3.12 so platform markers match the image:

```bash
docker run --rm -v "$PWD/apps/platform:/w" -w /w python:3.12-slim-bookworm \
  sh -c "pip install pip-tools && pip-compile --generate-hashes --strip-extras --output-file requirements.lock requirements.txt"
```

Base images are pinned by digest in `Dockerfile` and `compose.yaml`. Dependabot proposes weekly updates against `develop`. CI audits every lock with `pip-audit`, and `python scripts/check_ci_pins.py` fails when a package in `requirements.txt` or `requirements-dev.in` is missing from its lock or a lock entry lacks a hash.

## Machine-readable results

New single and comparison runs publish `summary.json` and `equity.json` alongside the HTML, ledger and manifest. Discover available artifacts through `GET /v1/runs/{id}`. Earlier runs retain their original downloads. For a local run or replay, pass `--summary summary.json --equity equity.json`.

Both JSON documents carry `version: 1`. The summary includes `symbol` and `quote_currency` when supplied with the dataset. The replay manifest records these values so replay reproduces the summary. Summary returns, drawdowns and weights are fractions. Equity, DCA differences and reserves use the input's quote currency. Completed trades count closed trades, while the ledger includes buys and skipped orders. DCA differences are null when DCA is absent. Reserve fields apply to DipDCA. Equity contains one ordered UTC bar timestamp array and one equally long array of close valuations per portfolio, including benchmarks. Values retain engine precision.

Portfolio and walk-forward summaries include `sharpe_ratio`, `sortino_ratio`,
`calmar_ratio`, `win_rate`, and `profit_factor`. Win rate is a fraction. Undefined
ratios are `null`. The profit factor is `"infinite"` when there are realized gains
and zero realized losses. See the [performance ratio definitions](../../README.md#performance-ratios).

## Observability

Use these endpoints on the default loopback listener:

```bash
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/readyz
curl -fsS http://127.0.0.1:8765/metrics
curl -fsS http://127.0.0.1:8765/capacity
```

- `/healthz` checks the database connection. The Compose API healthcheck uses `/readyz`, which also verifies the CLI SHA-256 and exact migration set. It returns HTTP 503 on a missing or newer migration: mixed schema/application versions are intentionally not treated as ready. It rehashes the CLI only when the file metadata changes, comparing the result to the build loaded at startup.
- `/metrics` is an unauthenticated, instance-wide scrape in local mode only: it is not project scoped and is unavailable in shared mode. Keep it on loopback (`127.0.0.1`, the Compose default). Do not expose it through a public reverse proxy or bind a local-mode API directly to a public interface. The worker does not listen for HTTP.
- `/capacity` is a private execution-capacity signal that answers in local and shared mode: the current build, live compatible workers (count and newest/oldest `last_seen` age), queued/running counts and oldest queued age, and the age of the last completed synthetic run. A worker counts as live only while its heartbeat is within 3 × the worker lease (90 seconds at the default 30-second lease), the same grace reconcile uses to fail stranded builds; a dead worker's stale heartbeat does not count. It is not in the public API schema and carries no project or run identifiers. In shared mode it is operator-only: only the Local project owner, authenticated with Basic auth using the owner token, may read it — unauthenticated requests get 401 and other accounts get 403. Keep it on loopback like `/metrics`. Alert when `workers.compatible` is 0, when the oldest queued age keeps growing, or when the last synthetic completion is older than the canary interval plus its margin. The API never blocks startup or submissions on worker presence, and this endpoint adds no admission gating.
- A synthetic run is an ordinary run marked `"synthetic": true` on submission; it cannot copy another run, and an idempotency key distinguishes a synthetic submission from an ordinary one with the same dataset and options. Run a small canary from an external prober on a schedule (for example every 60 seconds, on a dedicated project) so `synthetic.last_completed_seconds` proves a submission can still complete end to end. In shared mode the dedicated canary project needs quota headroom for the outage window: the default active-run quota is 10 per project (`QBT_MAX_ACTIVE_RUNS_PER_PROJECT`), and a stalled canary fills it in ~10 minutes at a 60-second interval, after which submissions get 429 instead of 202 — treat a 429 from the prober as "capacity gone", or raise the canary project's quota. Repeating a synthetic run un-marks it: a repeat is stored with `origin_kind='repeat'`, so it no longer counts toward `synthetic.last_completed_seconds`.
- `qbt_runs{state}` and `qbt_run_failures{error_class}` are current counts of stored runs; retention can decrease them. `qbt_queue_oldest_seconds` is zero when no run is queued. `qbt_run_duration_seconds{state}` is the mean elapsed time from first start to finish, including any retry delays, for stored runs with both timestamps. `qbt_http_requests_total{method,route,status}` counts responses using route templates, and `qbt_http_request_seconds` measures time to response headers. HTTP measurements reset on API restart.

The API echoes a single `X-Request-ID` of 1–128 visible ASCII characters, or generates an ID if it is absent or invalid. API request logs include that ID, the method, route template, status and elapsed time. The API and worker both log the run and project IDs where available, so use the run ID to trace a request into the worker. Use opaque request IDs, not credentials. An unexpected API error before response headers also logs its exception type and request ID, without raw exception text. The worker logs claims, publication, terminal failures with their class, and lost leases. Its `storage_retry` event uses separate `storage_operation`, `storage_failure` and `exception_type` fields, without logging backend messages, credentials, or URLs. Logs stay plain text by default. Launch both services with `QBT_LOG_FORMAT=json` for JSON lines for the `qbt.api` and `qbt.worker` loggers, for example `QBT_LOG_FORMAT=json docker compose up -d`. Uvicorn and third-party libraries keep their own logging configuration. When running Uvicorn directly, use `--no-access-log` to avoid its separate log of raw URLs.

## Platform tests

The runtime and development lock files target Linux with Python 3.12 (the
container and CI environment). On other hosts, use a Linux container for the
locked installation. From the repository root, install the platform and test
dependencies:

```bash
python -m pip install --require-hashes -r apps/platform/requirements.lock
python -m pip install --require-hashes -r apps/platform/requirements-dev.lock
ruff check apps sdk scripts
```

When changing `requirements-dev.in`, regenerate its lock with the runtime lock
as a constraint so the test and runtime environments agree on shared packages:

```bash
docker run --rm -v "$PWD/apps/platform:/w" -w /w python:3.12-slim-bookworm \
  sh -c 'pip install pip-tools && pip-compile --generate-hashes --no-emit-index-url --strip-extras \
    -c requirements.lock --output-file=requirements-dev.lock requirements-dev.in'
```

Run the test profiles from a clean checkout. Use the locked Python environment
above (Python 3.12), or set `PYTHON` to its interpreter. For profiles that need
the host CLI, build it with `cargo build --locked --release --bin qbt` or set
`QBT_BINARY` to an executable from this checkout. Report tests need working
Fontconfig and a sans-serif font; on Debian/Ubuntu install
`libfontconfig-dev` and `fonts-dejavu-core` for local builds.

| Profile | Command | Prerequisites |
| --- | --- | --- |
| CLI smoke | `bash scripts/test_profiles.sh cli` | Host CLI, Python, checked-in sample data. Writes its own smoke artifacts under `.e2e/`. |
| Platform unit | `bash scripts/test_profiles.sh unit` | Locked Python environment and host CLI (API catalog and adapter checks). No PostgreSQL, S3, or browser. |
| Platform PostgreSQL | `bash scripts/test_profiles.sh db` | Locked Python environment, host CLI, `DATABASE_URL` for a disposable database; loopback port 8765 free. |
| S3 | `bash scripts/test_profiles.sh s3` | Locked Python environment, private disposable bucket with conditional PutObject and signed URLs; S3 test variables and test credentials below. No PostgreSQL or host CLI. |
| Browser | `bash scripts/test_profiles.sh browser` | Platform PostgreSQL prerequisites plus Chromium and its system libraries. |
| Compose smoke/restore | `bash scripts/test_profiles.sh compose` | A running disposable Compose project (see below) and Python. Builds and uses a CLI inside the stack. |

For the PostgreSQL and browser profiles, use a test login that can create and
drop databases. Never use a deployment database. Install a browser first if
system Chromium or Google Chrome is unavailable:

```bash
export DATABASE_URL=postgresql://postgres:qbt@127.0.0.1:5432/qbt
bash scripts/test_profiles.sh db
python -m playwright install chromium
bash scripts/test_profiles.sh browser
```

The HTTP and browser parity checks build their reference report and ledger using the host
CLI in a temporary directory. The parity helper does not read `.e2e/` or require the CLI
smoke profile to run first. The DB/browser profiles start the needed local
API and worker themselves. Direct pytest callers can opt in to an independently
started test API and worker with `QBT_TEST_REUSE_SERVICES=1`.

For the S3 profile, point at a **test-only** S3-compatible service (CI uses
RustFS). Pre-create a private test bucket and use credentials for that bucket:

```bash
export QBT_TEST_OBJECT_ENDPOINT=http://127.0.0.1:19000
export QBT_TEST_OBJECT_BUCKET=qbt-test
# Configure test-only AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_DEFAULT_REGION.
bash scripts/test_profiles.sh s3
```

Start the Compose smoke with its own project and local port. Run this in a
subshell so the environment and teardown are scoped to this test:

```bash
(
  set -e
  export COMPOSE_PROJECT_NAME="qbt-test-$$" QBT_PORT=18765
  trap 'docker compose down --volumes' EXIT
  docker compose up --build --wait --wait-timeout 90
  bash scripts/test_profiles.sh compose
)
```

The Compose profile runs the local API/artifact and PostgreSQL backup/restore
smoke; the additional paired PostgreSQL/RustFS restore uses the separate CI
recipe in `.github/workflows/compose.yml`. Python test profiles select the
registered `db`, `browser`, `s3` and `compose` markers and set
`QBT_TEST_FORBID_SKIPS=1`. Direct pytest runs can set the same variable to
fail on skips. Keep loopback addresses exempt from any HTTP proxy.

### Optional AI rule drafts

Configure `QBT_LLM_URL` (the provider's OpenAI-compatible API base, such as a
`/v1` URL), `QBT_LLM_MODEL`, and, if required, `QBT_LLM_API_KEY` on the API
service. Keep the key server-side. A provider with an API key must use HTTPS
unless it is local (loopback HTTP); remote HTTP with a key disables drafting. The API
POSTs to `<base>/chat/completions` without following redirects. Leaving either
URL or model unset disables drafting.

The **Draft with AI** action sends the typed request, the public rule catalog
and an example to that provider, not the current rule, project ID, dataset,
run history or account credentials. Do not put secrets in your request.
The response is bounded, parsed as JSON and checked by QBT's rule validator.
A draft does not start a run. Review or edit it and use the normal backtest
form to submit; exact repeats use the saved rules without contacting the
provider. One 30-second deadline bounds the entire provider exchange.

For a shared deployment with a network provider, set these five positive
integers on **every API replica**. Migrate the shared database to schema 10
before deploying; mismatched schema versions are refused. Configure the same
provider, model, quota and bounds on every replica pointed at that database.

| Setting | Meaning |
| --- | --- |
| `QBT_LLM_DRAFT_DAILY_BUDGET_NANO_USD` | Per-project UTC-day ceiling, in billionths of a US dollar |
| `QBT_LLM_DRAFT_INPUT_TOKEN_LIMIT` | Input tokens reserved per call; must cover prompt/catalog UTF-8 bytes plus 256 for framing |
| `QBT_LLM_DRAFT_OUTPUT_TOKEN_LIMIT` | Output tokens reserved per call and requested as `max_completion_tokens` |
| `QBT_LLM_DRAFT_INPUT_NANO_USD_PER_TOKEN` | Conservative upper-bound input rate for the configured model |
| `QBT_LLM_DRAFT_OUTPUT_NANO_USD_PER_TOKEN` | Conservative upper-bound output rate, including any billed reasoning |

The provider must obey the output cap and report integer `usage.prompt_tokens`
and `usage.completion_tokens`, including any billed reasoning. Use a
provider-side spend cap: the byte estimate, configured rates, and reported
tokens are not a guarantee of billed cost. Ten attempts per rolling minute and
the estimated daily quota are enforced together per project across replicas.
The API commits the whole per-call reservation before requesting an answer.
It never refunds that reservation, including after a timeout, restart, or
missing receipt. Missing usage or overage discards the draft, and a recorded
overage stops new reservations for that project for the remainder of the
reservation's UTC day. An already admitted call may be in flight.

Quota exhaustion returns 429. A lower configured daily ceiling applies to
new admissions immediately. Once the project has admitted a call, raising
the ceiling cannot restore headroom that UTC day; increases take effect
on the next UTC day. Missing quota configuration in shared mode or
unavailable quota storage prevents a provider call. To audit, a database
operator may group `qbt_rule_draft_calls` by project and UTC reservation day:
sum `reserved_nano_usd`, sum observed `estimated_nano_usd` separately, and
count `reserved`, `usage_unknown`, `failed` and `overage` without treating
them as zero-cost successes. The table does not store prompts, responses,
keys or provider error strings. For retention, archive and remove only old
days (allow at least one full intervening UTC day), as the migrator, never
delete the active window to refill quota.

Private local mode without all five settings retains the existing no-spend-
accounting behavior only if **none** of the settings is set: ten requests per
project per minute per process. Configure all five to opt in locally. A
half-configured quota is refused, not bypassed. Do not mix unmetered local and
metered replicas or roll back to an older unmetered build with a paid network
provider enabled.

`QBT_LLM_STUB_FILE` is a test-only API setting. In disposable tests it
selects a local JSON completion fixture rather than contacting a provider;
a missing fixture disables drafting in that mode.

### Platform CLI subprocess environment

The API, dataset inspection and worker pass only an explicit allowlist to
the QBT CLI. It includes executable and temporary paths, OS runtime/locale
settings and thread controls. Only the worker injects its own per-attempt
`QBT_PROGRESS_FILE`. Database, object-store, and model credentials are not
passed from the parent service. CLI backtraces stay disabled even when the
service sets `RUST_BACKTRACE`; this keeps crash diagnostics from inheriting
the service's verbosity. The worker resolves the configured QBT executable
to an absolute path; the child uses the allowlisted `PATH` for its own
executable discovery. This does not isolate a process from the
filesystem or network and does not establish a resource bound for untrusted
parsing; D-010 must still be addressed separately before shared hosting.
The regression scan checks direct standard-library `subprocess` calls and
their import aliases in service code. Review indirect calls and any new
process-launch APIs separately; `run_cli.py` deliberately uses `os.execv`
to preserve the worker's already filtered environment.
