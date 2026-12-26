# Paper agents MVP engineering work

This application is separate from the QBT platform and uses simulated funds only.
No application here performs a live brokerage operation, transfers money, or
publishes an API on the public internet.

## Run locally

From the repository root, use Python 3.12:

```sh
python -m unittest discover -s apps/agents/tests -v
python -m unittest apps.agents.deploy.test_deploy -v
```

[Offline replay](README.md) runs without dependencies or credentials. With a
disposable local PostgreSQL 16 database and the hash-locked platform Python
dependencies installed, set `QBT_AGENTS_TEST_DSN` and run
`python -m scripts.run_agent_db_tests` from repository root. If
`QBT_AGENTS_LOCAL_TEST_DSN` is set, it must be exactly the same disposable DSN;
otherwise this runner sets it for its subprocesses, preventing supervisor
fallback to a Compose database. For the separate supervisor drill, export
both variables to the same disposable database explicitly. This is the CI
database lane: configuration must be usable, the complete agent test package
is discovered, and any skip or failure makes the command fail. The fast offline
lane above intentionally permits skips. The database lane exercises the durable
runtime and cross-component model-to-fill paths using fake HTTP providers.
Never point a test at a shared or production database.

- [Durable runtime](runtime.md): session configuration, lease, journal,
  reservations, order outbox, broker reconciliation, explicit pause/cancel.
- [Model gateway](README-models.md): pinned OpenAI and Anthropic adapters,
  validated proposals, bounded in-process budget and sanitized receipts.
- [Alpaca Paper](README-alpaca.md): separate simulated execution and read-only
  market data. The guarded cycle binds a specific dedicated paper account.
- [Offline evaluation](README-evaluation.md): compare two captured policies
  and a scheduled DCA-style baseline under one fixture; reproduce the report
  without model calls. The scheduled fixture is not the Rust QBT DCA.
- [Private staging](deploy/README.md): fake-only Docker Compose configuration,
  persistent venue fixture, health/pause controls and a crash drill.
- [OKX Demo fixture](README-okx-demo.md): offline portability check only. No
  production signing or network transport is included because the regional
  demo endpoint is not a separate REST host.

## What the two test tracks prove

In `run_cycle`, a trusted caller supplies the closed bar, a fresh execution
quote, market-session state and cash/quantity for the session's configured
paper account. The policy does not see the post-close quote. A separate
runtime checks exposure, available funds and known state before sending a
limit order through a paper-only adapter. A repeated observation is skipped
before the model is called again. On restart, the cycle reconciles externally
submitted orders but holds any unsent outbox order for explicit resolution
rather than submitting it against a different quote. The gateway's budget
is an estimate, not a provider billing cap. The guarded venue cycle reserves
the configured maximum in PostgreSQL before a call and does not refund
ambiguous calls. Reservations and pinned config survive restarts. A provider-reported token-cap breach
persists a session pause and its typed reason; a fresh gateway cannot clear it.
An operator should review the estimate and provider usage before explicitly
resuming the session; replace the already halted gateway process as needed.

Each poll reconciles venue orders before fetching cash/position. A balance pause
can verify a matching fresh snapshot while paused, but only an operator can
resume afterward. A temporary exchange-clock failure skips new decisions for
the tick without stopping the polling loop or skipping order reconciliation.

The explicit operator command `python -m apps.agents.paper_poll --help` exposes
one paper tick by default and offers an explicitly bounded polling loop.
It fetches one-minute closed bars and a separate fresh quote, then uses the
guarded path above. There is no remote call until an operator supplies a bound
session and credentials and explicitly invokes it. A broker adapter is **not**
preconfigured in private staging. Actual market-data entitlement, provider
credentials, a dedicated paper account, hosting approval and a measured
seven-day soak remain deployment gates. Do not copy real credentials into the fixture deployment
or infer remote/live fill quality from the offline outcome.
