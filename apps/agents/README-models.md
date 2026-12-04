# Paper agent model gateway

`ModelGateway` implements the offline `DecisionProvider` interface and makes exactly one bounded transport attempt for each admitted observation. It is not a broker client, never submits an order, and does not change the default network-free CLI. Configure a separate gateway for each experiment with an explicit provider, dated model ID, token caps, deadline, body sizes, a maximum call count, and a maximum reserved cost. Pass its provider API key from the operator's secret store, not from a file committed with the experiment. No external API key or service is required by the tests.

Use `gateway.decide(snapshot)` to retain the typed `Proposal` and sanitized `Receipt`. The latter records the protocol version, model, config/body digests, call index, reservation, observed token usage, and an enumerated failure reason, if any. `decision.as_record()` returns a JSON-ready version; `gateway.propose(snapshot)` intentionally returns only the legacy proposal for compatibility with the first offline paper slice. Store recorded decisions for deterministic replay rather than calling a provider again.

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
