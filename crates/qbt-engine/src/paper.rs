//! Incremental paper simulation. It consumes recorded OHLCV bars and never places orders.

use crate::{
    backtest::{BacktestResult, OrderEvent, Simulation, StrategyRun},
    data::Bar,
    run::RunSpec,
};
use anyhow::{Result, bail, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
const FNV_PRIME: u64 = 0x0100_0000_01b3;
const CHECKPOINT_VERSION: u32 = 1;

pub struct PaperSession {
    spec: RunSpec,
    strategy_revision: String,
    bars: Vec<Bar>,
    bars_hash: u64,
    sim: Option<Simulation>,
    ledger_rows: usize,
}

#[derive(Debug)]
pub enum PushOutcome {
    Duplicate,
    Applied(Vec<OrderEvent>),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PaperCheckpoint {
    pub version: u32,
    pub spec: RunSpec,
    pub strategy_revision: String,
    pub bars: usize,
    pub last_timestamp: Option<DateTime<Utc>>,
    pub bars_fnv1a64: String,
    pub ledger_rows: usize,
    pub cash: f64,
    pub position_quantity: f64,
    pub last_equity: f64,
}

impl PartialEq for PaperCheckpoint {
    fn eq(&self, other: &Self) -> bool {
        self.mismatch(other).is_none()
            && matches!(
                (serde_json::to_vec(&self.spec), serde_json::to_vec(&other.spec)),
                (Ok(left), Ok(right)) if left == right
            )
    }
}

impl PaperCheckpoint {
    fn mismatch(&self, other: &Self) -> Option<&'static str> {
        [
            ("version", self.version == other.version),
            ("bars", self.bars == other.bars),
            ("bars_fnv1a64", self.bars_fnv1a64 == other.bars_fnv1a64),
            (
                "last_timestamp",
                self.last_timestamp == other.last_timestamp,
            ),
            ("ledger_rows", self.ledger_rows == other.ledger_rows),
            ("cash", self.cash.to_bits() == other.cash.to_bits()),
            (
                "position_quantity",
                self.position_quantity.to_bits() == other.position_quantity.to_bits(),
            ),
            (
                "last_equity",
                self.last_equity.to_bits() == other.last_equity.to_bits(),
            ),
            (
                "strategy_revision",
                self.strategy_revision == other.strategy_revision,
            ),
        ]
        .into_iter()
        .find_map(|(field, equal)| (!equal).then_some(field))
    }
}

impl PaperSession {
    /// Start a single-strategy session. External cash flows and benchmarks are not supported.
    pub fn new(spec: RunSpec) -> Result<Self> {
        ensure!(
            spec.strategies.len() == 1 && !spec.include_benchmarks,
            "Paper sessions require exactly one strategy and no benchmarks"
        );
        ensure!(
            spec.config.cash_flows.is_empty(),
            "Cash flows are not supported for paper sessions"
        );
        spec.validate()?;
        spec.config.validate_account()?;
        spec.budget.validate()?;
        let strategy = &spec.strategies[0];
        strategy.validate_runtime_for(spec.config.timeframe)?;
        let revision = fnv1a(FNV_OFFSET, &serde_json::to_vec(strategy)?);
        let strategy_revision = format!("{}@{revision:016x}", strategy.name());
        Ok(Self {
            spec,
            strategy_revision,
            bars: Vec::new(),
            bars_hash: FNV_OFFSET,
            sim: None,
            ledger_rows: 0,
        })
    }

    /// Apply the previous close's signal at this bar's open, then mark the account at its close.
    pub fn push_bar(&mut self, bar: Bar) -> Result<PushOutcome> {
        if let Some(last) = self.bars.last() {
            if bar.timestamp == last.timestamp {
                if values(&bar).map(f64::to_bits) == values(last).map(f64::to_bits) {
                    return Ok(PushOutcome::Duplicate);
                }
                bail!("Conflicting bar at {}", bar.timestamp);
            }
            ensure!(
                bar.timestamp > last.timestamp,
                "Out-of-order bar {} after {}",
                bar.timestamp,
                last.timestamp
            );
            self.spec.config.timeframe.validate_gap(
                last.timestamp,
                bar.timestamp,
                self.bars.len() + 1,
                false,
            )?;
        }
        bar.validate(self.bars.len() + 1)?;

        let mut events = Vec::new();
        let bars_hash = hash_bar(self.bars_hash, &bar);
        if let Some(sim) = &mut self.sim {
            self.bars.push(bar);
            // Paper steps have no external flows and record events in memory.
            sim.step(&self.bars, self.bars.len() - 2, |event| {
                events.push(event);
                Ok(())
            })
            .expect("paper simulation step must be infallible");
        } else {
            let strategy = &self.spec.strategies[0];
            let run = StrategyRun::for_strategy(strategy, self.spec.config.timeframe)?;
            self.sim = Some(Simulation::new(
                &self.spec.config,
                run,
                &self.spec.budget,
                0,
                &bar,
            )?);
            self.bars.push(bar);
        }
        self.bars_hash = bars_hash;
        self.ledger_rows += events.len();
        Ok(PushOutcome::Applied(events))
    }

    pub fn result(&self) -> Option<BacktestResult> {
        self.sim
            .as_ref()
            .filter(|_| self.bars.len() >= 2)
            .map(Simulation::result)
    }

    pub fn checkpoint(&self) -> PaperCheckpoint {
        let capital = self.spec.config.initial_capital;
        let (cash, position_quantity, last_equity) = self
            .sim
            .as_ref()
            .map_or((capital, 0.0, capital), Simulation::account_snapshot);
        PaperCheckpoint {
            version: CHECKPOINT_VERSION,
            spec: self.spec.clone(),
            strategy_revision: self.strategy_revision.clone(),
            bars: self.bars.len(),
            last_timestamp: self.bars.last().map(|bar| bar.timestamp),
            bars_fnv1a64: format!("{:016x}", self.bars_hash),
            ledger_rows: self.ledger_rows,
            cash,
            position_quantity,
            last_equity,
        }
    }

    /// Rebuild the runtime from the prefix covered by the checkpoint and verify the snapshot.
    ///
    /// The checkpoint supplies the trusted run spec. Replay checks consistency with the
    /// history and saved account but does not authenticate the checkpoint or detect changes
    /// to settings that leave these checks unchanged.
    pub fn restore(checkpoint: &PaperCheckpoint, history: &[Bar]) -> Result<Self> {
        ensure!(
            checkpoint.version == CHECKPOINT_VERSION,
            "Unsupported paper checkpoint version {}",
            checkpoint.version
        );
        let history = history.get(..checkpoint.bars).ok_or_else(|| {
            anyhow::anyhow!("Checkpoint does not match the recorded history: bars")
        })?;
        let mut session = Self::new(checkpoint.spec.clone())?;
        for bar in history {
            session.push_bar(bar.clone())?;
        }
        if let Some(field) = checkpoint.mismatch(&session.checkpoint()) {
            bail!("Checkpoint does not match the recorded history: {field}");
        }
        Ok(session)
    }
}

fn values(bar: &Bar) -> [f64; 5] {
    [bar.open, bar.high, bar.low, bar.close, bar.volume]
}

fn fnv1a(mut hash: u64, bytes: &[u8]) -> u64 {
    for &byte in bytes {
        hash = (hash ^ u64::from(byte)).wrapping_mul(FNV_PRIME);
    }
    hash
}

fn hash_bar(mut hash: u64, bar: &Bar) -> u64 {
    hash = fnv1a(hash, &bar.timestamp.timestamp().to_le_bytes());
    hash = fnv1a(hash, &bar.timestamp.timestamp_subsec_nanos().to_le_bytes());
    for value in values(bar) {
        hash = fnv1a(hash, &value.to_le_bytes());
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        backtest::{
            BacktestConfig, Backtester, BuyBudget, CashFlow, ExecutionPolicy, MinNotionalScope,
            Remainder,
        },
        data::PriceSeries,
        run::{BUILTINS, builtin_strategy},
        strategy::Strategy,
    };
    use chrono::Duration;
    use std::{collections::HashMap, path::Path};

    fn sample() -> Result<PriceSeries> {
        PriceSeries::from_path(
            Path::new(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../data/sample_btc_1h.csv"
            )),
            "BTC".into(),
        )
    }

    fn spec(strategy: Strategy) -> RunSpec {
        RunSpec {
            version: RunSpec::VERSION,
            strategies: vec![strategy],
            config: BacktestConfig {
                initial_capital: 1800.0,
                ..Default::default()
            },
            budget: BuyBudget {
                daily_limit: Some(50.0),
                entry_amount: Some(20.0),
                min_notional: Some(1.0),
                include_fees: true,
            },
            include_benchmarks: false,
        }
    }

    fn dca() -> RunSpec {
        spec(Strategy::DCA {
            interval_hours: 24,
            amount: 10.0,
        })
    }

    fn feed(session: &mut PaperSession, bars: &[Bar]) -> Result<Vec<OrderEvent>> {
        let mut ledger = Vec::new();
        for bar in bars {
            let PushOutcome::Applied(events) = session.push_bar(bar.clone())? else {
                panic!("Unexpected duplicate {}", bar.timestamp);
            };
            ledger.extend(events);
        }
        Ok(ledger)
    }

    fn assert_events(actual: &[OrderEvent], expected: &[OrderEvent]) {
        assert_eq!(actual.len(), expected.len());
        for (a, b) in actual.iter().zip(expected) {
            assert_eq!(a.signal_time, b.signal_time);
            assert_eq!(a.execution_time, b.execution_time);
            assert_eq!(a.side, b.side);
            assert_eq!(a.status, b.status);
            assert_eq!(a.price.to_bits(), b.price.to_bits());
            assert_eq!(a.quantity.to_bits(), b.quantity.to_bits());
            assert_eq!(a.fee.to_bits(), b.fee.to_bits());
            assert_eq!(a.cash.to_bits(), b.cash.to_bits());
        }
    }

    #[test]
    fn all_five_strategies_match_the_historical_result_and_ledger() -> Result<()> {
        let series = sample()?;
        for name in BUILTINS {
            let spec = spec(builtin_strategy(name, &HashMap::new())?);
            let mut historical = Vec::new();
            let result = Backtester::new(spec.config.clone()).run_with_budget(
                &series,
                &spec.strategies[0],
                &spec.budget,
                |event| {
                    historical.push(event);
                    Ok(())
                },
            )?;
            let mut paper = PaperSession::new(spec)?;
            assert!(paper.result().is_none());
            assert!(feed(&mut paper, &series.bars[..1])?.is_empty());
            assert!(paper.result().is_none());
            let ledger = feed(&mut paper, &series.bars[1..])?;
            assert_events(&ledger, &historical);
            assert_eq!(paper.checkpoint().ledger_rows, ledger.len());
            assert_eq!(
                serde_json::to_value(paper.result().unwrap())?,
                serde_json::to_value(result)?,
                "{name}"
            );
        }
        Ok(())
    }

    #[test]
    fn restart_after_two_thousand_bars_is_exact() -> Result<()> {
        let series = sample()?;
        let spec = spec(builtin_strategy("MomentumSMA", &HashMap::new())?);
        let mut original = PaperSession::new(spec.clone())?;
        let all_events = feed(&mut original, &series.bars)?;

        let mut first = PaperSession::new(spec)?;
        let mut restarted_events = feed(&mut first, &series.bars[..2000])?;
        let checkpoint = first.checkpoint();
        drop(first);

        let mut restarted = PaperSession::restore(&checkpoint, &series.bars[..2000])?;
        assert!(matches!(
            restarted.push_bar(series.bars[1999].clone())?,
            PushOutcome::Duplicate
        ));
        assert_eq!(checkpoint, restarted.checkpoint());
        restarted_events.extend(feed(&mut restarted, &series.bars[2000..])?);
        assert_events(&restarted_events, &all_events);
        assert_eq!(restarted.checkpoint(), original.checkpoint());
        assert_eq!(
            serde_json::to_value(restarted.result())?,
            serde_json::to_value(original.result())?
        );
        Ok(())
    }

    #[test]
    fn restart_keeps_a_pending_volume_capped_order() -> Result<()> {
        let series = PriceSeries::from_path(
            Path::new(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../data/thin-volume-hourly.csv"
            )),
            "THIN".into(),
        )?;
        let mut spec = spec(Strategy::DCA {
            interval_hours: 24,
            amount: 100.0,
        });
        spec.budget = BuyBudget::default();
        spec.config.execution = ExecutionPolicy::VolumeCapped {
            version: 1,
            participation: 0.5,
            remainder: Remainder::Carry { max_bars: 2 },
            min_notional_scope: MinNotionalScope::Order,
        };
        let mut first = PaperSession::new(spec)?;
        let early = feed(&mut first, &series.bars[..2])?;
        assert_eq!(early[0].status, "partial");
        let checkpoint = serde_json::from_slice(&serde_json::to_vec(&first.checkpoint())?)?;
        let mut restarted = PaperSession::restore(&checkpoint, &series.bars)?;
        let continued = feed(&mut first, &series.bars[2..])?;
        let resumed = feed(&mut restarted, &series.bars[2..])?;
        assert_events(&resumed, &continued);
        assert_eq!(first.checkpoint(), restarted.checkpoint());
        Ok(())
    }

    #[test]
    fn conflicting_out_of_order_gapped_and_invalid_bars_do_not_change_state() -> Result<()> {
        let series = sample()?;
        let mut paper = PaperSession::new(dca())?;
        feed(&mut paper, &series.bars[..2])?;
        let checkpoint = paper.checkpoint();
        let mut changed = series.bars[1].clone();
        changed.close += 1.0;
        assert!(
            paper
                .push_bar(changed)
                .unwrap_err()
                .to_string()
                .contains("Conflicting bar at ")
        );
        let earlier = paper
            .push_bar(series.bars[0].clone())
            .unwrap_err()
            .to_string();
        assert_eq!(
            earlier,
            format!(
                "Out-of-order bar {} after {}",
                series.bars[0].timestamp, series.bars[1].timestamp
            )
        );
        let gap = paper
            .push_bar(series.bars[3].clone())
            .unwrap_err()
            .to_string();
        assert_eq!(
            gap,
            format!(
                "Bar 3: expected consecutive hourly bars, found {} followed by {}",
                series.bars[1].timestamp, series.bars[3].timestamp
            )
        );
        let mut invalid = series.bars[2].clone();
        invalid.volume = -1.0;
        assert_eq!(
            paper.push_bar(invalid).unwrap_err().to_string(),
            "Bar 3: volume must be finite and nonnegative (found -1)"
        );
        assert_eq!(checkpoint, paper.checkpoint());
        assert!(matches!(
            paper.push_bar(series.bars[2].clone())?,
            PushOutcome::Applied(_)
        ));
        Ok(())
    }

    #[test]
    fn checkpoint_rejects_tampering_and_round_trips_exact_float_bits() -> Result<()> {
        let series = sample()?;
        let mut paper = PaperSession::new(dca())?;
        feed(&mut paper, &series.bars[..20])?;
        let checkpoint = paper.checkpoint();
        let decoded: PaperCheckpoint = serde_json::from_slice(&serde_json::to_vec(&checkpoint)?)?;
        assert_eq!(checkpoint, decoded);
        assert_eq!(
            checkpoint,
            PaperSession::restore(&decoded, &series.bars)?.checkpoint()
        );
        let mut modified = decoded;
        modified.cash = f64::from_bits(modified.cash.to_bits() + 1);
        assert_eq!(
            PaperSession::restore(&modified, &series.bars)
                .err()
                .unwrap()
                .to_string(),
            "Checkpoint does not match the recorded history: cash"
        );
        let mut changed_history = series.bars[..20].to_vec();
        changed_history[3].volume += 1.0;
        assert_eq!(
            PaperSession::restore(&checkpoint, &changed_history)
                .err()
                .unwrap()
                .to_string(),
            "Checkpoint does not match the recorded history: bars_fnv1a64"
        );
        let mut encoded = serde_json::to_value(checkpoint)?;
        encoded["unexpected"] = serde_json::json!(true);
        assert!(
            serde_json::from_value::<PaperCheckpoint>(encoded)
                .unwrap_err()
                .to_string()
                .contains("unknown field")
        );
        Ok(())
    }

    #[test]
    fn restore_rejects_each_inconsistent_checkpoint_field() -> Result<()> {
        let series = sample()?;
        let mut paper = PaperSession::new(dca())?;
        feed(&mut paper, &series.bars[..20])?;
        let checkpoint = paper.checkpoint();
        assert_eq!(
            PaperSession::restore(&checkpoint, &series.bars[..19])
                .err()
                .unwrap()
                .to_string(),
            "Checkpoint does not match the recorded history: bars"
        );

        let mut invalid_version = checkpoint.clone();
        invalid_version.version = 2;
        assert_eq!(
            PaperSession::restore(&invalid_version, &series.bars)
                .err()
                .unwrap()
                .to_string(),
            "Unsupported paper checkpoint version 2"
        );

        type Tamper = fn(&mut PaperCheckpoint);
        let cases: [(&str, Tamper); 5] = [
            ("last_timestamp", |checkpoint| {
                checkpoint.last_timestamp = None
            }),
            ("ledger_rows", |checkpoint| checkpoint.ledger_rows += 1),
            ("position_quantity", |checkpoint| {
                checkpoint.position_quantity =
                    f64::from_bits(checkpoint.position_quantity.to_bits() + 1);
            }),
            ("last_equity", |checkpoint| {
                checkpoint.last_equity = f64::from_bits(checkpoint.last_equity.to_bits() + 1);
            }),
            ("strategy_revision", |checkpoint| {
                checkpoint.strategy_revision.push('0')
            }),
        ];
        for (field, tamper) in cases {
            let mut modified = checkpoint.clone();
            tamper(&mut modified);
            assert_eq!(
                PaperSession::restore(&modified, &series.bars)
                    .err()
                    .unwrap()
                    .to_string(),
                format!("Checkpoint does not match the recorded history: {field}")
            );
        }
        Ok(())
    }

    #[test]
    fn rejects_unsupported_session_options() -> Result<()> {
        let mut with_benchmarks = dca();
        with_benchmarks.include_benchmarks = true;
        assert!(
            PaperSession::new(with_benchmarks)
                .err()
                .unwrap()
                .to_string()
                .contains("no benchmarks")
        );
        let mut with_flow = dca();
        with_flow.config.cash_flows.push(CashFlow {
            timestamp: Utc::now() + Duration::hours(1),
            amount: 10.0,
        });
        assert_eq!(
            PaperSession::new(with_flow).err().unwrap().to_string(),
            "Cash flows are not supported for paper sessions"
        );
        let mut no_strategy = dca();
        no_strategy.strategies.clear();
        assert!(PaperSession::new(no_strategy).is_err());
        let mut multiple = dca();
        multiple.strategies.push(multiple.strategies[0].clone());
        assert_eq!(
            PaperSession::new(multiple).err().unwrap().to_string(),
            "Paper sessions require exactly one strategy and no benchmarks"
        );
        Ok(())
    }
}
