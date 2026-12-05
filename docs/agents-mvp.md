# Paper-first agent architecture

Status: accepted design for the MVP; items below are not claims of deployed capability. Track delivery in [#209](https://github.com/ILayZ/QBT/issues/209). Active work lands on `develop` through PRs. Existing QBT users, artifacts and release cadence are not coupled to agent dependencies.

## Decision and repository boundary

Keep a separate application under `apps/agents` in the QBT monorepo. The QBT engine and CLI remain the source of historical backtests and deterministic baseline runs; agents import no platform internals and neither the existing platform API nor its workers import the agents application. Exchange versioned data/snapshot formats and invoke a pinned QBT CLI for baseline runs. Revisit shared libraries only after two concrete consumers agree on semantics. The first local fixture is not the QBT engine and does not imply parity. An independent release cycle, team or access boundary would justify extracting the app later.

The prototype runs offline from a CLI. The target staging shape is an agents API and a supervisor worker, with isolated database credentials, on one private Linux host. The same PostgreSQL server may host QBT and the agents database; do not share tables, storage credentials, tokens, or deployment gates. No message bus or general multi-agent runtime is required.

## Decision, permission and execution

```text
MarketData -> immutable Observation -> Policy/Model -> Intent
                    PortfolioView ----^                |
                                                       v
                                          deterministic Risk gate
                                                       |
                                         reservation + order outbox
                                                       |
                                   local simulator / PaperExecution
                                                       |
                           venue events -> reconciliation -> ledger
```

- **Observation:** record instrument ID (venue, symbol and quote currency), UTC bar-end/event time, receipt time, source, timeframe, closed-bar data and portfolio view. Validate continuity against the market calendar; never let a strategy see a price received after the decision. An instrument catalog owns tick/lot and market-session rules; use fixed precision quantities and currencies.
- **Policy:** returns a versioned HOLD or long-only target intent, with an optional short rationale. The model never chooses endpoints, accesses credentials, calculates authoritative balances, or places orders. Treat external text as data. Pin provider/model/config per experiment; validate structured output independently; malformed output, timeout and budget exhaustion yield a logged HOLD, not a hidden model fallback.
- **Risk:** deterministic code sizes and rounds orders, checks allowed instruments, freshness, venue capability, market hours, pending exposure, available cash, turnover, risk caps and a persistent pause. Default deny. Separate the operator's pause, which inhibits new orders, from an explicit cancel action; never auto-liquidate as a side effect of pause.
- **Paper execution:** only explicit paper credentials and a fixed venue allowlist; no live flag, funding or withdrawal API, and no credentials in prompts. Each adapter advertises supported capabilities. The fixture fills at or after the next open; external fills come from the venue and must not be presented as matching the fixture or real-world liquidity.
- **Ledger and recovery:** venue is authoritative for external orders and fills; journal is authoritative for what the agent saw and why it acted. Record immutable inputs, proposal, risk verdict, order/fill lifecycle and derived cash/positions. Use stable IDs, reservation and outbox atomically, and fence workers by run lease. On timeout, resolve the same client order ID and reconcile before retry, never blindly resubmit. Deduplicate fills by venue identity and quarantine discrepancies before allowing new orders.
- **Isolation:** use a dedicated paper account per concurrently executing agent or independently provisioned account partition; otherwise compare agents locally. Never let independent agents compete for the same available cash.

## Two evaluation modes

Recorded-intent replay reconstructs deterministic decisions, risk and simulated outcomes without model calls. Compare pinned policy/provider versions and an existing QBT strategy on the same recorded observations, symbols, fees, budgets and fill assumptions; record any semantic mismatch. A new model run is a new experiment, not a promise of bitwise reproduction. Separately report online paper reliability, including skips, ambiguous orders and reconciled fills. Include exposure, turnover, drawdown, costs and provider latency; do not interpret paper P&L as live performance.

## Milestones

| Work | Prerequisites |
| --- | --- |
| [#210 Offline agent, deterministic replay and decision journal](https://github.com/ILayZ/QBT/issues/210) | None. No credentials. |
| [#211 Durable paper sessions and execution guard](https://github.com/ILayZ/QBT/issues/211) | #210; fake broker and fault injection |
| [#214 Typed model gateway and two pinned providers](https://github.com/ILayZ/QBT/issues/214) | #210; stubs before authorized external calls |
| [#212 Alpaca Paper and market-data adapter](https://github.com/ILayZ/QBT/issues/212) | #210, #211; validate paper account/data entitlement before use |
| [#213 Comparable agent and baseline runs](https://github.com/ILayZ/QBT/issues/213) | #210, #214 |
| [#215 Private staging and seven-day paper soak](https://github.com/ILayZ/QBT/issues/215) | #211, #212; separately authorized hosting and paper credentials |
| [#216 Second spot demo portability probe](https://github.com/ILayZ/QBT/issues/216) | #212; verify OKX Demo access before work requiring credentials |

MVP exit: one paper agent survives a week and a forced restart without duplicate orders; the pause works; each state change can be traced to observed inputs; and saved intents replay without providers. Start with one Alpaca Paper instrument, then a US stock and supported spot pair as available. OKX Demo is a portability check, not an MVP blocker; futures, leverage, real funds, transfers and public service are out of scope.


## Agent Lab follow-up

[Agent Lab #219](https://github.com/ILayZ/QBT/issues/219) adds a separate
offline research workflow on top of the paper-only implementation.
Funding and cost assumptions are held constant across plain DCA, a deterministic
deferral rule and captured agent actions. A training window selects one
challenger; independent holdouts can reject it but do not select a replacement.
There is no automatic promotion. The offline report is designed to explain
decisions and execution, not give trading advice. See the
[Agent Lab walkthrough](../apps/agents/README-lab.md).
