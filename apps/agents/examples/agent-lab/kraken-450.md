# Kraken BTC/USD study (#450)

The requested UTC interval is `[2023-01-01T00:00:00Z, 2026-07-01T00:00:00Z)`, exactly 30,648 hourly bars including the 24-hour warm-up. Source is the official [Kraken historical OHLCVT archive](https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data), member `XBTUSD_60.csv`. The archive manifest reports release r1, generated 2026-10-01, with data through 2026-09-30.

## Initial source audit

| Check | Result |
| --- | --- |
| Hourly rows in scope | 30,627 |
| Duplicated timestamps | 0 |
| Missing timestamps | 21 |
| SHA-256 of archive member | `8e223ba40708314039ed95dfdff9c833d8f5341b43b59a95d73bc8aba132baed` |
| SHA-256 of in-scope raw rows | `6e401c01a0460135ddbd36b0a8cb64463178003038c3665afea8ea5077b72405` |
| Longest uninterrupted hourly segment | 6,870 rows, `[2024-04-14T09:00:00Z, 2025-01-25T15:00:00Z)` |

Missing UTC hour opens, with inclusive ranges:

- 2023-05-07 20:00
- 2024-01-08 09:00–10:00
- 2024-01-20 17:00–20:00
- 2024-04-14 04:00–08:00
- 2025-01-25 15:00–17:00
- 2025-08-28 09:00
- 2025-11-01 16:00–20:00

All 21 missing hours open between 04:00 and 20:00 UTC. The v1 contribution at 00:00 UTC and possible fill hours at 01:00–03:00 UTC each have observed bars in every test day. The gaps still invalidate the contiguous-hour input contract and affect hourly observation and feature clocks.

The importer rejected the source at row 3046 with `duplicate, unordered or missing hour`. The official 1-, 5- and 15-minute archive members contain zero candles in all 21 gaps. For each missing hour, the [Kraken Trades API](https://docs.kraken.com/exchange/guides/general/historical-data) was queried with `since` set to one nanosecond before the hour and `count=1`. All 21 returned the first trade at or after the following hour. There were no traded opens or closes to reconstruct. The SHA-256 of the local timestamp-and-ID verification record is `63e9b4f0338bd9c86b4dc256f07b3eed78d1765b624649498694b8e2a4a3fdbb`.

| CRC-verified archive member | SHA-256 |
| --- | --- |
| `XBTUSD_1.csv` | `4e4f3fea9de2655e8da4751efbbf72c4c319447c337adf079c1bcd70a0c91e17` |
| `XBTUSD_5.csv` | `f97bed90bb2361fb2199abf3697304979489e49ae07c7aeccd4f48dc0a7bfdc6` |
| `XBTUSD_15.csv` | `4cbb39ef577e383b13cbff81ee2973a38eed4b6d5d250c0388300bcf1e05a9f9` |

The authorized v2 study keeps the original folds and fills the calendar with 21 explicitly marked valuation-only rows. Each marker uses the prior traded close for both open and close, including during causal feature computation. The simulator rejects any contribution or potential fill window that overlaps a marker, and rejects any queued fill on a marked hour in every policy. A marked row may contribute to valuation and feature clocks.

## Requested protocol

| Fold | Train start UTC | Validation start UTC | Test start UTC | Exclusive test end UTC |
| --- | --- | --- | --- | --- |
| 0 | 2023-01-02 | 2024-10-01 | 2025-01-01 | 2025-07-01 |
| 1 | 2023-01-02 | 2025-04-01 | 2025-07-01 | 2026-01-01 |
| 2 | 2023-01-02 | 2025-10-01 | 2026-01-01 | 2026-07-01 |

All boundaries are at midnight UTC. Template v1 sets five seeds and 100,000 steps per trial for each of PPO, A2C and DQN, with selection at 50,000 or 100,000 steps using validation only. Each arm uses a $100 daily contribution, two-hour deferral, 0.001 fee and 0.0005 slippage. LLM evidence is outside this run. Operating costs remain unknown.

From a clean checkout, use the verified Kraken archive member and checked-in study metadata to reproduce the input. The public Kraken download supplies a split ZIP archive. Assemble its parts in numeric order before extracting `XBTUSD_60.csv`, or extract only its ZIP member via byte ranges with CRC verification. Keep the member local.

```bash
PYTHONPATH=. python apps/agents/examples/agent-lab/canonicalize_kraken_450.py \
  --member "$work/XBTUSD_60.csv" --out "$work/input"
```

The canonicalizer verifies the exact archive member, then emits the standard `timestamp,open,close` CSV and the [RL data](../../lab_rl_data.py) source JSON. Verify the resulting input hashes by running the preparation tool.

```bash
PYTHONPATH=. python apps/agents/examples/agent-lab/prepare_kraken_450.py \
  --bars "$work/input/bars.csv" --source "$work/input/source.json" \
  --valuation-only "$work/input/valuation-only.json" --out "$work/prepared"
```

Record the resulting canonical protocol and input hashes externally before training. Run the existing [CPU training and scoring procedure](../../README-lab-rl-score.md), using one clean output directory for each fold and recording the ordered training-ledger hashes externally before scoring. The externally recorded [input pins](kraken-450/inputs.json) bind the [protocol](kraken-450/protocol.json), [manifest](kraken-450/manifest.json) and [valuation-only hours](kraken-450/valuation-only.json). The [acquisition provenance](kraken-450/provenance.json) distinguishes the marks from trades.

The clean CPU environment passed the 32-step compatibility smoke for all three backends. FinRL source revision is `be9fca7f592fabada1efce64ffeb013b07a5c453` and the downloaded source SHA-256 is `51805e0f3f88131fac26a8ae284985e0df0b1699f27ecde1c2fcfb4eb8d7a6e7`. Keep raw bars and checkpoint archives outside Git.
