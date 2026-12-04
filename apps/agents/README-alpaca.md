# Alpaca Paper adapter

This is a paper-only implementation of the common `PaperVenue` contract
([#212](https://github.com/ILayZ/QBT/issues/212)). It does not activate a
service or submit any orders as part of setup or testing.

- **Execution:** `AlpacaPaper(key_id, secret)` speaks only HTTPS to
  `paper-api.alpaca.markets`. There is no hostname override or live version.
  Before submission it probes the paper account and the exact instrument.
  US-equity orders use whole shares, a regular-session-only clock gate,
  limit price and DAY time-in-force. The conservative tick is $0.01 at or
  above $1 and $0.0001 below $1. USD spot crypto uses GTC limits and requires
  current trade increment, minimum order size and price increment from asset
  metadata. Both reject nonconforming size or price rather than rounding it.
  The adapter checks paper cash for buys, not buying power, and available long
  quantity for sells. These are additional checks, not a replacement for the
  runtime's exclusive-account and reservation protections. They are snapshots
  and assume no third-party writer on the account.
- **Order recovery:** callers assign a stable client order ID and perform
  lookup by the same ID after an ambiguous response. No write retries are
  built into the adapter. A 404 lookup is a missing observation, not proof
  that an ambiguous submit can be repeated. `VenueOrder` contains cumulative
  quantity and average price; never record each poll as a new fill. A cancel
  acknowledgment may represent a pending cancellation; poll the same ID
  again until terminal. Unrecognized statuses, mismatched identities and
  inconsistent snapshots fail closed.
- **Market data:** `AlpacaMarketData()` is a separate read-only adapter for
  `data.alpaca.markets` with its own optional credentials. Do not copy the
  execution secret into the data adapter. Equity bars use raw IEX data and
  crypto uses the US feed. Select `1Min`, `5Min` or `1Hour` and give explicit
  timezone-aware start, end and observation cut-off. The adapter returns UTC
  bars with a strictly increasing start time, and drops incomplete bars as
  of the requested cutoff. Ordering and duplicate handling across pages, and
  equity-session/calendar continuity, are responsibilities of the caller.
- **Transport:** no automatic redirects or environmental proxies; response
  size and socket timeout are bounded. Failure messages omit response bodies
  and credentials. Default routing is hard-coded; tests inject a fake transport.

Run all local agent tests:

```sh
python3 -m unittest discover -s apps/agents/tests -v
```

Provider contracts are based on Alpaca's documentation:
[Paper Trading](https://docs.alpaca.markets/us/docs/paper-trading),
[asset metadata](https://docs.alpaca.markets/us/reference/get-v2-assets-symbol_or_asset_id),
[order types and lifecycle](https://docs.alpaca.markets/us/docs/orders-at-alpaca),
[order lookup](https://docs.alpaca.markets/us/reference/getorderbyclientorderid),
and [spot crypto trading](https://docs.alpaca.markets/us/docs/crypto-trading).
This code was verified with contract fixtures only. Data entitlements,
account eligibility, network reachability, simulator fills and venue behavior
with real paper credentials have not been verified. A remote paper smoke test
must be separately authorized; live execution is out of scope.
