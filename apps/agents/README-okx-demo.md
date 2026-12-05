# OKX Demo SPOT: offline portability probe

This is a fixture adapter, **not an integration or feature switch**. It accepts a sealed-in-code fixture transport with prerecorded responses; it has no HTTP/WebSocket client, base-URL selection, signing, account access, credential handling, or live fallback. It must not be added to the supervisor’s execution configuration.

The [OKX EEA API guide](https://my.okx.com/docs-v5/en/) lists the **same REST host** (`eea.okx.com`) for production and Demo, calls for a dedicated Demo key, and requires `x-simulated-trading: 1`. Its listed Demo WebSocket host (`wseeapap.okx.com`) is distinct, but has not been validated against this runtime’s full trade and recovery contract. The [OKX Europe Demo guide](https://www.okx.com/en-eu/help/how-do-i-use-demo-trading) explains the feature; account-specific access, eligible instruments, permissions and observed fills remain **unverified**. No sign-in or remote requests were made.

The fixtures exercise single-instrument SPOT, cash limit orders, exact Decimal tick/lot and minimum-size validation reconstructed from the instrument response, case-sensitive ASCII client IDs, cumulative fills, and explicit handling of acknowledgments versus actual cancellation/settlement. Unlike Alpaca’s slash-delimited crypto IDs, this adapter uses OKX’s dash-delimited IDs. It refuses incompatible client IDs instead of stripping punctuation or truncating; if a future runtime changes ID format, define a collision-resistant and durable mapping before onboarding the venue. It does not infer a 24/7 execution guarantee from the instrument type.

Test from the repository root:

```sh
python3 -m unittest discover -s apps/agents/tests -p 'test_okx_demo.py' -v
```

A future account probe requires separately authorized Demo-only access. Before enabling network integration, prove a Demo-only path end to end, including instrument availability, fail-closed account binding, preflight capability checks, exact lookup and cancel semantics, restart, and conflicting/late fills. **Do not point this prototype at the shared production REST host.** The offline PR can be reviewed independently of that proof.
