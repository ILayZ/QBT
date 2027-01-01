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

The importer rejected the source at row 3046 with `duplicate, unordered or missing hour`. Further source checks must establish exact actual trade-derived opens and closes before using any additional rows.

## Requested protocol

| Fold | Train start UTC | Validation start UTC | Test start UTC | Exclusive test end UTC |
| --- | --- | --- | --- | --- |
| 0 | 2023-01-02 | 2024-10-01 | 2025-01-01 | 2025-07-01 |
| 1 | 2023-01-02 | 2025-04-01 | 2025-07-01 | 2026-01-01 |
| 2 | 2023-01-02 | 2025-10-01 | 2026-01-01 | 2026-07-01 |

All boundaries are at midnight UTC. Template v1 sets five seeds and 100,000 steps per trial for each of PPO, A2C and DQN, with selection at 50,000 or 100,000 steps using validation only. Each arm uses a $100 daily contribution, two-hour deferral, 0.001 fee and 0.0005 slippage. LLM evidence is outside this run. Operating costs remain unknown.

Run the preparation tool from a clean checkout after authorizing and verifying the complete dataset. The input format is the standard `timestamp,open,close` CSV and the [RL data](../../lab_rl_data.py) source JSON. Set venue to `Kraken` and retain raw acquisition and conversion provenance separately.

```bash
PYTHONPATH=. python apps/agents/examples/agent-lab/prepare_kraken_450.py \
  --bars "$work/kraken-bars.csv" --source "$work/source.json" --out "$work/prepared"
```

Record the resulting canonical protocol and input hashes externally before training. Run the existing [CPU training and scoring procedure](../../README-lab-rl-score.md), using one clean output directory for each fold and recording the ordered training-ledger hashes externally before scoring. The preregistered real run produces no verified pins until exact input coverage passes.

The clean CPU environment passed the 32-step compatibility smoke for all three backends. FinRL source revision is `be9fca7f592fabada1efce64ffeb013b07a5c453` and the downloaded source SHA-256 is `51805e0f3f88131fac26a8ae284985e0df0b1699f27ecde1c2fcfb4eb8d7a6e7`. Keep raw bars and checkpoint archives outside Git.
