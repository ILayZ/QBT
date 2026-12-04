use crate::backtest::{
    BacktestConfig, BacktestResult, Backtester, BuyBudget, OrderEvent, StrategyRun,
};
use crate::data::{PriceSeries, Timeframe};
use crate::strategy::{Strategy, dsl};
use anyhow::{Result, bail, ensure};
use serde::{Deserialize, Serialize};

pub use crate::strategy::catalog::{BUILTINS, builtin_strategy, builtin_strategy_for};

/// The unit of work completed by the engine, independent of report publication.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProgressUnit {
    Bars,
    Portfolios,
    Windows,
    Trials,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct RunProgress {
    pub unit: ProgressUnit,
    pub completed: usize,
    pub total: usize,
}

/// Resolved simulation inputs. The caller supplies the matching price series.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RunSpec {
    pub version: u32,
    pub strategies: Vec<Strategy>,
    pub config: BacktestConfig,
    pub budget: BuyBudget,
    pub include_benchmarks: bool,
}

impl RunSpec {
    pub const VERSION: u32 = 1;

    /// Check that all requested strategies can run before starting simulation or creating reports.
    pub fn validate(&self) -> Result<()> {
        ensure!(
            self.version == Self::VERSION,
            "Unsupported RunSpec version {}",
            self.version
        );
        ensure!(!self.strategies.is_empty(), "Select at least one strategy");
        for strategy in &self.strategies {
            validate_strategy(strategy, self.config.timeframe)?;
        }
        Ok(())
    }

    /// Execute strategies on independent accounts. Emit ledger events only for selected strategies.
    pub fn execute(
        &self,
        series: &PriceSeries,
        record: impl FnMut(&str, OrderEvent) -> Result<()>,
    ) -> Result<Vec<BacktestResult>> {
        self.execute_with_progress(series, record, |_| {})
    }

    /// Report bars for a single portfolio and completed portfolios for a comparison.
    pub fn execute_with_progress(
        &self,
        series: &PriceSeries,
        mut record: impl FnMut(&str, OrderEvent) -> Result<()>,
        mut progress: impl FnMut(RunProgress),
    ) -> Result<Vec<BacktestResult>> {
        self.validate()?;
        let bt = Backtester::new(self.config.clone());
        let total = self.strategies.len() + usize::from(self.include_benchmarks) * 2;
        if total == 1 {
            let strategy = &self.strategies[0];
            let result = bt.run_with_bar_progress(
                series,
                strategy,
                &self.budget,
                |event| record(strategy.name(), event),
                |completed| {
                    progress(RunProgress {
                        unit: ProgressUnit::Bars,
                        completed,
                        total: series.len(),
                    })
                },
            )?;
            return Ok(vec![result]);
        }

        let mut report_portfolios = |completed| {
            progress(RunProgress {
                unit: ProgressUnit::Portfolios,
                completed,
                total,
            })
        };
        let mut results = Vec::with_capacity(total);
        report_portfolios(0);
        for strategy in &self.strategies {
            let result = bt.run_with_budget(series, strategy, &self.budget, |event| {
                record(strategy.name(), event)
            })?;
            results.push(result);
            report_portfolios(results.len());
        }
        if self.include_benchmarks {
            let benchmark_budget = BuyBudget {
                min_notional: self.budget.min_notional,
                ..BuyBudget::default()
            };
            results.push(bt.run_with_runtime(
                series,
                StrategyRun::benchmark("Cash", crate::strategy::cash_runtime()),
                &BuyBudget::default(),
                0,
                |_| Ok(()),
                |_| {},
            )?);
            report_portfolios(results.len());
            let capital = self.config.initial_capital;
            let fee = self.config.trading_fee;
            let affordable = capital / (1.0 + fee);
            let amount = if affordable + affordable * fee > capital {
                affordable.next_down()
            } else {
                affordable
            };
            results.push(bt.run_with_runtime(
                series,
                StrategyRun::benchmark(
                    "Buy and hold",
                    crate::strategy::buy_and_hold_runtime(amount),
                ),
                &benchmark_budget,
                0,
                |_| Ok(()),
                |_| {},
            )?);
            report_portfolios(results.len());
        }
        Ok(results)
    }
}

/// Check one strategy's own settings at the given bar timeframe.
pub(crate) fn validate_strategy(strategy: &Strategy, timeframe: Timeframe) -> Result<()> {
    if let Strategy::BarRuleV1(rule) = strategy {
        rule.validate()?;
    }
    if let Strategy::Rule(document) = strategy {
        document.validate().map_err(dsl::format_errors)?;
    }
    if let Strategy::Custom { name, .. } = strategy {
        bail!(
            "Unsupported Custom strategy {name:?}. Use a built-in strategy listed by `qbt strategies`."
        );
    }
    strategy.validate_timeframe(timeframe)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::Bar;
    use chrono::{TimeZone, Utc};

    fn hourly_series(hours: i64) -> PriceSeries {
        PriceSeries {
            symbol: "TEST".into(),
            bars: (0..hours)
                .map(|hour| Bar {
                    timestamp: Utc.timestamp_opt(hour * 3600, 0).unwrap(),
                    open: 100.0,
                    high: 100.0,
                    low: 100.0,
                    close: 100.0,
                    volume: 1.0,
                })
                .collect(),
        }
    }

    #[test]
    fn reports_work_for_single_comparison_and_walk_forward_runs() -> Result<()> {
        let series = hourly_series(2160);
        let mut spec = RunSpec {
            version: RunSpec::VERSION,
            strategies: vec![builtin_strategy("dca", &Default::default())?],
            config: BacktestConfig::default(),
            budget: BuyBudget::default(),
            include_benchmarks: false,
        };
        let mut progress = Vec::new();
        spec.execute_with_progress(&series, |_, _| Ok(()), |event| progress.push(event))?;
        assert_eq!(progress.first().unwrap().completed, 0);
        assert_eq!(progress.last().unwrap().completed, series.len());
        assert!((3..=101).contains(&progress.len()));
        assert!(
            progress
                .windows(2)
                .all(|pair| pair[0].completed < pair[1].completed)
        );
        assert!(
            progress
                .iter()
                .all(|event| event.unit == ProgressUnit::Bars && event.total == series.len())
        );

        spec.include_benchmarks = true;
        progress.clear();
        spec.execute_with_progress(&series, |_, _| Ok(()), |event| progress.push(event))?;
        let expected = |unit, total| {
            (0..=total)
                .map(|completed| RunProgress {
                    unit,
                    completed,
                    total,
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(progress, expected(ProgressUnit::Portfolios, 3));

        let bt = Backtester::new(spec.config);
        progress.clear();
        let config = crate::backtest::WalkForwardConfig {
            train_months: 1,
            test_months: 1,
            step_months: 1,
        };
        let result = bt.walk_forward_with_progress(
            &series,
            |_, _| spec.strategies[0].clone(),
            &config,
            &spec.budget,
            |event| progress.push(event),
        )?;
        assert_eq!(result.out_of_sample_results.len(), 2);
        assert_eq!(progress, expected(ProgressUnit::Windows, 2));
        Ok(())
    }

    #[test]
    fn replay_resolved_spec() -> Result<()> {
        let spec = RunSpec {
            version: RunSpec::VERSION,
            strategies: vec![builtin_strategy("dca", &Default::default())?],
            config: BacktestConfig::default(),
            budget: BuyBudget::default(),
            include_benchmarks: true,
        };
        let series = hourly_series(3);
        let mut replay: RunSpec = serde_json::from_str(&serde_json::to_string(&spec)?)?;
        let run = |spec: &RunSpec| {
            let mut ledger = Vec::new();
            let results = spec.execute(&series, |name, event| {
                ledger.push((name.to_owned(), event.execution_time, event.quantity));
                Ok(())
            })?;
            Ok::<_, anyhow::Error>((serde_json::to_value(results)?, ledger))
        };
        let actual = run(&replay)?;
        assert_eq!(actual, run(&spec)?);
        assert_eq!(actual.0.as_array().unwrap().len(), 3);
        assert_eq!(actual.1.len(), 1);
        replay.version += 1;
        assert!(run(&replay).is_err());
        Ok(())
    }

    #[test]
    fn benchmark_runtimes_match_legacy_results() -> Result<()> {
        let series = hourly_series(48);
        let config = BacktestConfig {
            initial_capital: 1800.0,
            trading_fee: 0.001,
            slippage: 0.0005,
            risk_free_rate: 0.03,
            ..Default::default()
        };
        let bt = Backtester::new(config.clone());
        let cash_strategy = Strategy::Custom {
            name: "Cash".into(),
            config: serde_json::Value::Null,
        };
        let cash = bt.run(&series, &cash_strategy)?;
        let cash_runtime = bt.run_with_runtime(
            &series,
            StrategyRun::benchmark("Cash", crate::strategy::cash_runtime()),
            &BuyBudget::default(),
            0,
            |_| Ok(()),
            |_| {},
        )?;
        assert_eq!(
            serde_json::to_value(cash)?,
            serde_json::to_value(cash_runtime)?
        );

        let fee = config.trading_fee;
        let affordable = config.initial_capital / (1.0 + fee);
        let amount = if affordable + affordable * fee > config.initial_capital {
            affordable.next_down()
        } else {
            affordable
        };
        let legacy = Strategy::DCA {
            interval_hours: u32::MAX,
            amount,
        };
        let benchmark_budget = BuyBudget {
            min_notional: Some(1.0),
            ..BuyBudget::default()
        };
        let mut legacy_result =
            bt.run_with_budget(&series, &legacy, &benchmark_budget, |_| Ok(()))?;
        legacy_result.strategy_name = "Buy and hold".into();
        let runtime_result = bt.run_with_runtime(
            &series,
            StrategyRun::benchmark(
                "Buy and hold",
                crate::strategy::buy_and_hold_runtime(amount),
            ),
            &benchmark_budget,
            0,
            |_| Ok(()),
            |_| {},
        )?;
        assert_eq!(
            serde_json::to_value(legacy_result)?,
            serde_json::to_value(runtime_result)?
        );
        Ok(())
    }
}
