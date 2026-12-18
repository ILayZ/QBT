# Paper agent model gateway

`ModelGateway` implements the offline `DecisionProvider` interface and makes exactly one bounded transport attempt for each admitted observation. It is not a broker client, never submits an order, and does not change the default network-free CLI. Configure a separate gateway for each experiment with an explicit provider, dated model ID, token caps, deadline, body sizes, a maximum call count, and a maximum reserved cost. Pass its provider API key from the operator's secret store, not from a file committed with the experiment. No external API key or service is required by the tests.

Use `gateway.decide(snapshot)` to retain the typed `Proposal` and sanitized `Receipt`. The latter records the protocol version, model, config/body digests, call index, reservation, observed token usage, a usage-based cost estimate, and an enumerated failure reason, if any. `decision.as_record()` returns a JSON-ready version; `gateway.propose(snapshot)` intentionally returns only the legacy proposal for compatibility with the first offline paper slice. Store recorded decisions for deterministic replay rather than calling a provider again.

The outbound request contains only the current closed-bar observation and a fixed instruction; it contains no credentials, arbitrary prompt, untrusted prose, or previous conversations. It uses [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=chat) or [Anthropic strict tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/strict-tool-use); the single Anthropic tool encodes an intent and has no handler. Responses are validated independently against the existing typed HOLD/long-only intent. Calls use a fixed HTTPS endpoint; no redirects, retries, or automatic fallback. Invalid responses, policy refusals, rate limits and provider faults yield HOLD plus a reason. A caller deadline cannot cancel a request already accepted upstream, so the charge remains reserved and the same gateway won't start another transport call until the outstanding one returns.

## Limits and pricing

Caps are in process, per gateway (one caller slot). For each admitted request reserve the full configured estimate:

```
input_token_cap * input_nano_usd_per_token
  + output_token_cap * output_nano_usd_per_token
```

This estimate is charged to the local budget before network I/O and never refunded, including on an error. Choose pricing conservatively according to the provider and your account; for unit conversion, $1 per million tokens is 1000 nano-USD per token. Output tokens are capped in the provider request, and the request body plus a margin must fit the configured input cap estimate. Actual provider tokenization, hidden framing and billing are outside this module's control: use the provider's own spending controls for a billing guarantee. A response reporting tokens over a cap yields HOLD and halts additional calls. Cross-process or restart-persistent budgeting must be handled by the supervising runtime; starting a new gateway resets the in-memory reservation counter.

## Test

```sh
python3 -m unittest discover -s apps/agents/tests -p 'test_model_gateway.py' -v
```

This exercises both protocol shapes, limits, and error handling with local stubs, plus an offline paper simulation using the gateway interface. No live vendor credentials or requests were used.


## Guarded paper-session budget evidence

The PostgreSQL paper poller reserves one call against the pinned model config
and observation before provider I/O. It then writes at most one sanitized
receipt for that reservation, tied to the same worker lease epoch. The full
amount and call count remain charged regardless of outcome, even if a provider
reports lower usage or a worker exits before recording a receipt. A replacement
worker will not resend that observation to obtain a receipt.

Use the read-only operator command against the paper session's database:

```sh
python -m apps.agents.operator --session SESSION --confirm-paper-only model-budget
```

The report separates reserved nano-USD, locally priced usage, explicitly
`not_sent` preflight failures, unknown-usage and unmatched receipts, and
reservations without a receipt. Known preflight failures still consume their
local reservation. A missing or unmatched receipt is not evidence of no charge.
The estimate uses the pinned local token rates, not a vendor invoice. No API
key, prompt or provider body is persisted by receipt settlement.

A recorded over-cap reply produces HOLD, and its receipt and pause commit
together. A reply received after lease loss cannot commit under either lease:
a new epoch refuses new model reservations if a predecessor's reservation
has no matched local settlement (`reported`, `not_sent` or `overage`).
This includes old journal reservations that predate the lease-epoch receipts.
The `unresolved_prior_epoch` count shows these conservatively blocked entries.
A recorded timeout also stops further model authorizations, even in the current
epoch. A reply arriving after the gateway's deadline isn't consumed or treated
as a receipt; QBT does not claim to know its usage or provider charge.
The session still permits independent operator actions, but resume does not
erase the spend stop. Investigate provider usage and pricing before independently
provisioning a new session.

These counters are for one guarded paper session. They do not enforce a project
quota across replicas of the separate platform rule-draft endpoint. Replicated
drafting needs a shared, scoped quota and billing reconciliation before raising
limits; this change does not enable replication or change existing draft limits.


### Durable model-stop diagnostics

The paper operator's `status` and `model-budget` commands, and the
supervised poll fixture's `health` JSON, expose
`model_stop_reason`. Reasons are `overage`, `timeout_usage_unknown`,
`unresolved_prior_epoch`, or `budget_exhausted`, in that priority order.
Ordinary exhaustion is shown after a durable admission denial is recorded on
a closed-bar decision, until a later reservation supersedes it. A non-timeout
unknown-usage receipt remains charged; on its own it does not stop calls in the
same lease, but unresolved usage from another epoch blocks further admission.

`null` does not prove that the configured policy can make a new call.
Supervised health samples via one separate read-only worker. Without a fresh
successful sample, `model_health_available` is false. These reads never block
the poll loop or renew its heartbeat. A fresh, healthy worker can still be
reconciling while model decisions are stopped; the health command's exit code
continues to reflect the existing runtime health check, not model recovery
or replenishment. No diagnostic clears a latch or refunds a reservation.
