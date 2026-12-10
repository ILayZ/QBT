# Private agents staging (paper only)

This Compose project is a **fake venue** smoke and fault-injection environment.
It never sends requests to broker APIs or model providers, requires live credentials, or uses real funds.
It starts the PostgreSQL-backed durable runtime, not the existing QBT platform
or a public web interface. Broker-specific testing and the authorized seven-day
soak are separate gates; a green fake run does not satisfy those gates.

## Start and operate privately

Run from the repository root with Docker Engine and the Compose v2 plugin:

```sh
umask 077
secret_dir="$(mktemp -d)"
openssl rand -hex 32 > "$secret_dir/db-password"
# Compose locally bind-mounts the file; the services must be able to read it.
# The parent directory remains mode 0700 on the host.
chmod 0444 "$secret_dir/db-password"
export QBT_AGENTS_SECRET_PATH="$secret_dir/db-password"
dc() { docker compose -f apps/agents/deploy/compose.yaml "$@"; }
dc config --quiet
dc up --build --wait
dc exec -T supervisor python -m apps.agents.deploy.supervisor status
dc exec -T supervisor python -m apps.agents.deploy.supervisor pause
dc exec -T supervisor python -m apps.agents.deploy.supervisor status
dc exec -T supervisor python -m apps.agents.deploy.supervisor resume
```

The design has no published ports and an internal-only Compose network. The
agent database and volumes are separate from the existing QBT platform. Keep
the secret file for this instance's lifetime; on an initialized PostgreSQL
volume changing this file does **not** rotate the stored password. For shared
hosts protect access to the Docker socket and the private directory. Use
`dc down` when done; it preserves the database and fake venue volume. Delete
them only when no evidence is needed, and keep both volumes together. Do not
scale the fixture supervisor: it shares a single heartbeat and venue file.
Docker uses the pinned Python and PostgreSQL images and the repository's
hash-locked driver versions.

The supervisor leases a single fixture session, drives one 10-unit simulated
limit order and reconciles across restarts. Its healthcheck requires a fresh
heartbeat written only after a successful runtime cycle; an intentional pause
still allows heartbeats and reconciliation. The restart brake marks the
service unhealthy but leaves reconciliation running; it will not resume
automatically. The operator pause prevents new
orders, but does not auto-cancel or liquidate existing positions. The fixture
has no autonomous strategy, market feed or exposed API.

A second service, `poll-fixture`, runs the same bounded `paper_poll` loop on
its own PostgreSQL session. It injects canned responses at the broker,
market-data and model HTTP transports, always returns HOLD from the model,
and rejects any order request. Its health check reads a separate heartbeat
and clears it on a tick error or shutdown. Inspect the sanitized tick JSON
with `dc logs poll-fixture`; this only demonstrates the software path,
not external broker access or uptime.

## Restart and pause fault drill

```sh
dc exec -T supervisor python -m apps.agents.deploy.supervisor drill
```

The drill creates a unique disposable session and uses a separate simulated
venue journal. It kills a child process **after** the venue records acceptance
but **before** the local transaction can record the reply. A replacement claims
a new lease, reconciles by the deterministic client ID and verifies that the
fill and submission count are each exactly one. It then verifies that pausing
rejects a fresh order and blocks dispatch. Capture the output JSON alongside
the exact commit. The exercise leaves evidence in that staging instance.

The unit suite is `python -m unittest apps.agents.deploy.test_deploy -v`.
For a local PostgreSQL integration without containers, set
`QBT_AGENTS_LOCAL_TEST_DSN` to an isolated disposable database with schema
creation permissions and `QBT_AGENTS_STATE_DIR` to an empty private directory,
then run `python -m apps.agents.deploy.supervisor drill`. Do not point the
override at a QBT platform or shared database. It is not a Compose setting.

The actual `apps.agents.paper_poll` entry point emits one JSON line per
attempted tick. Connection interruptions, lease contention, rejected
observations and temporary venue failures back off before the next tick.
It exits with code 2 for invalid configuration or an explicit guard/venue
rejection, 3 for transient failure at startup, the consecutive-failure
limit (default five), or a bounded run ending with a transient failure,
and 4 for unexpected software errors. Fatal software diagnostics omit
exception text and tracebacks. PostgreSQL connection establishment defaults
to five seconds per target; explicitly configured `connect_timeout` values
must be 1–30 seconds (libpq enforces a two-second minimum). Control-path
transactions (claim, status, reconciliation, balance checks and cancellation)
also carry a 10-second lock timeout and a 15-second statement timeout; an
expired wait is reported as a transient tick failure with `error_class`
`DatabaseLockTimeout`, `DatabaseStatementTimeout` or `DatabaseUnavailable`
(see `runtime.md`, "Bounded control-path database waits"). A lock timeout
counts as contention, like lease contention, and does not trip the restart
brake. The runner never retries an already
submitted order or replays a failed tick immediately; durable runtime
reconciliation still controls ambiguous submissions.

## Seven-day paper acceptance runbook (not run)

1. Separately approve the private host, provider costs and a dedicated
   **paper-only** account, then verify the venue endpoint and account
   capabilities. Use an isolated account for each agent; do not share
   balances. Confirm current instrument, lot size, session and data
   entitlements before enabling any order path. No live endpoint or account
   is an acceptable substitute.
2. Pin the code, configuration, selected model and market source. Start with
   one approved symbol, a small virtual cap and long-only limits. Baseline
   broker cash/positions and record the starting cursor before starting the
   actual paper worker. Do not copy real credentials into this fake Compose file.
3. For seven consecutive days collect UTC timestamps, heartbeats, attempts
   and fills grouped by client ID, discrepancies, pauses, market-data
   freshness, skips, API failures, model usage and state snapshots. Record
   the instrument's closed-session behavior, if applicable. Redact access
   details and market data outside its permitted redistribution scope.
4. Force a worker restart, a data outage and a lost acknowledgment in agreed
   test windows. Verify no new orders while quotes are stale, the venue is
   ambiguous, the market is closed or the operator pause is active. Verify
   no duplicate fills, unchanged pending reservations during ambiguity and
   reconciliation before replacing any order. If venue state cannot be
   proved, pause and investigate rather than blindly resubmitting.
5. Declare GO only if all fault cases have evidence, the pause works, and every
   order maps to an observed input, risk approval and venue fill/terminal status.
   Otherwise keep the test paper-only and report failure or untested cases.
   Do not claim real-market execution quality from simulator results.
