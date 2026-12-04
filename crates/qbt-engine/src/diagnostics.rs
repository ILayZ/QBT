use crate::backtest::{Backtester, BuyBudget, StrategyRun, validate_cash_flows};
use crate::data::{Bar, PriceSeries};
use crate::strategy::{Signal, Strategy};
use anyhow::Result;
use chrono::{DateTime, Utc};
use serde::Serialize;

#[derive(Debug)]
pub(crate) struct Decision {
    pub index: usize,
    pub timestamp: DateTime<Utc>,
    pub signal: Signal,
    pub explain: Vec<(String, Option<f64>)>,
}

#[derive(Debug, Serialize)]
pub struct LookaheadReport {
    pub checked_prefixes: Vec<usize>,
    /// Number of decision pairs actually compared (excludes the reference).
    pub comparisons: usize,
    pub divergence: Option<Divergence>,
}

#[derive(Debug, Serialize)]
pub struct Divergence {
    pub index: usize,
    pub timestamp: DateTime<Utc>,
    pub prefix_len: usize,
    pub full: Signal,
    pub truncated: Signal,
    pub node: Option<String>,
    pub input_start: DateTime<Utc>,
    pub input_end: DateTime<Utc>,
}

pub fn check_strategy_lookahead(
    bt: &Backtester,
    series: &PriceSeries,
    budget: &BuyBudget,
    strategy: &Strategy,
) -> Result<LookaheadReport> {
    let timeframe = bt.config.timeframe;
    strategy.validate_runtime_for(timeframe)?;
    let warm_up = match strategy {
        Strategy::Rule(document) => document.warm_up(),
        Strategy::DipDCA { lookback_hours, .. } => {
            usize::try_from((*lookback_hours as u128 * 3600) / timeframe.seconds() as u128)
                .unwrap_or(usize::MAX)
        }
        Strategy::MomentumSMA { lookback, .. } => *lookback as usize,
        Strategy::VolAdjustedDCA { vol_lookback, .. } => (*vol_lookback as usize).saturating_add(1),
        Strategy::RegimeSwitch {
            fast_sma, slow_sma, ..
        } => (*fast_sma).max(*slow_sma) as usize,
        _ => 1,
    };
    // Built-ins and rules are deliberately constructed from configuration only.
    // The generic checker passes each run's own input to data-dependent factories.
    check_lookahead(bt, series, budget, warm_up, |_| {
        StrategyRun::for_strategy(strategy, timeframe)
    })
}

pub(crate) fn check_lookahead<'a>(
    bt: &Backtester,
    series: &PriceSeries,
    budget: &BuyBudget,
    warm_up: usize,
    make: impl Fn(&[Bar]) -> Result<StrategyRun<'a>>,
) -> Result<LookaheadReport> {
    series.validate_with(bt.config.timeframe)?;
    validate_cash_flows(&bt.config.cash_flows, series, 0)?;
    let bars = &series.bars;
    let lengths = prefix_lengths(bars.len(), warm_up);
    let mut report = LookaheadReport {
        checked_prefixes: Vec::with_capacity(lengths.len()),
        comparisons: 0,
        divergence: None,
    };
    if !lengths.iter().any(|&len| len < bars.len()) {
        bt.config.validate_account()?;
        budget.validate()?;
        report.checked_prefixes = lengths;
        return Ok(report);
    }
    let full = bt.decision_trace(bars, make(bars)?, budget)?;
    for len in lengths {
        report.checked_prefixes.push(len);
        if len == bars.len() {
            continue;
        }
        let prefix = &bars[..len];
        let trace = bt.decision_trace(prefix, make(prefix)?, budget)?;
        let limit = report.divergence.as_ref().map_or(len, |d| d.index.min(len));
        for (original, truncated) in full.iter().zip(&trace).take(limit) {
            report.comparisons += 1;
            let node = first_differing_node(original, truncated);
            if original.signal != truncated.signal || node.is_some() {
                report.divergence = Some(Divergence {
                    index: original.index,
                    timestamp: original.timestamp,
                    prefix_len: len,
                    full: original.signal,
                    truncated: truncated.signal,
                    node,
                    input_start: prefix[0].timestamp,
                    input_end: prefix[len - 1].timestamp,
                });
                break;
            }
        }
        if report.divergence.as_ref().is_some_and(|d| d.index == 0) {
            break;
        }
    }
    Ok(report)
}

fn first_differing_node(full: &Decision, truncated: &Decision) -> Option<String> {
    for (a, b) in full.explain.iter().zip(&truncated.explain) {
        if a != b {
            return Some(a.0.clone());
        }
    }
    let shared = full.explain.len().min(truncated.explain.len());
    full.explain
        .get(shared)
        .or_else(|| truncated.explain.get(shared))
        .map(|entry| entry.0.clone())
}

fn prefix_lengths(n: usize, warm_up: usize) -> Vec<usize> {
    let start = warm_up.max(2);
    if start > n {
        return Vec::new();
    }
    if n <= 2000 {
        return (start..=n).collect();
    }
    let distance = (n - start) as u128;
    let mut lengths: Vec<_> = (0..500)
        .map(|i| start + (i * distance / 500) as usize)
        .chain([n - 1, n])
        .filter(|&len| len >= start)
        .collect();
    lengths.sort_unstable();
    lengths.dedup();
    lengths
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backtest::BacktestConfig;
    use crate::strategy::{BarContext, StrategyRuntime, dsl};
    use chrono::TimeDelta;

    struct FutureReadingRuntime {
        future_closes: Vec<f64>,
        values: Vec<(String, Option<f64>)>,
    }

    impl StrategyRuntime for FutureReadingRuntime {
        fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
            let close = context.bars[context.index].close;
            let next = self.future_closes.get(context.index + 1).copied();
            self.values = vec![
                ("entry.when.left".into(), Some(close)),
                ("entry.when.right".into(), next),
            ];
            if next.is_some_and(|next| next > close) {
                Signal::Buy { amount: 10.0 }
            } else {
                Signal::Hold
            }
        }

        fn explain(&self) -> Vec<(String, Option<f64>)> {
            self.values.clone()
        }
    }

    fn rising_series() -> PriceSeries {
        PriceSeries {
            symbol: "SYNTHETIC".into(),
            bars: (0..5)
                .map(|index| Bar {
                    timestamp: DateTime::<Utc>::UNIX_EPOCH + TimeDelta::hours(index),
                    open: 100.0,
                    high: 110.0,
                    low: 99.0,
                    close: 101.0 + index as f64,
                    volume: 10.0,
                })
                .collect(),
        }
    }

    #[test]
    fn precomputed_future_features_diverge_at_the_truncated_last_bar() -> Result<()> {
        let series = rising_series();
        let report = check_lookahead(
            &Backtester::new(BacktestConfig::default()),
            &series,
            &BuyBudget::default(),
            1,
            |bars| {
                Ok(StrategyRun::benchmark(
                    "test-only",
                    Box::new(FutureReadingRuntime {
                        future_closes: bars.iter().map(|bar| bar.close).collect(),
                        values: Vec::new(),
                    }),
                ))
            },
        )?;
        let d = report.divergence.expect("future close must be detected");
        assert_eq!(report.checked_prefixes, vec![2, 3, 4, 5]);
        assert_eq!((d.index, d.prefix_len), (1, 2));
        assert_eq!(d.timestamp, series.bars[1].timestamp);
        assert_eq!(
            (d.input_start, d.input_end),
            (series.bars[0].timestamp, d.timestamp)
        );
        assert_eq!(d.full, Signal::Buy { amount: 10.0 });
        assert_eq!(d.truncated, Signal::Hold);
        assert_eq!(d.node.as_deref(), Some("entry.when.right"));
        Ok(())
    }

    struct ContextFutureReader;

    impl StrategyRuntime for ContextFutureReader {
        fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
            if context.bars.get(context.index + 1).is_some() {
                Signal::Buy { amount: 10.0 }
            } else {
                Signal::Hold
            }
        }
    }

    #[test]
    fn future_bar_in_context_diverges_without_constructor_state() -> Result<()> {
        let series = rising_series();
        let bt = Backtester::new(BacktestConfig::default());
        let budget = BuyBudget::default();
        let runtime = || StrategyRun::benchmark("test-only", Box::new(ContextFutureReader));
        let report = check_lookahead(&bt, &series, &budget, 1, |_| Ok(runtime()))?;
        let d = report
            .divergence
            .expect("next bar must be visible only in the reference");
        assert!(report.comparisons > 0);
        assert_eq!((d.index, d.prefix_len), (1, 2));
        assert_eq!(d.full, Signal::Buy { amount: 10.0 });
        assert_eq!(d.truncated, Signal::Hold);

        let mut orders = Vec::new();
        bt.run_with_runtime(
            &series,
            runtime(),
            &budget,
            0,
            |event| {
                orders.push(event);
                Ok(())
            },
            |_| {},
        )?;
        assert!(orders.is_empty(), "ordinary backtests must remain causal");
        Ok(())
    }

    #[test]
    fn warm_up_without_a_proper_prefix_is_inconclusive() -> Result<()> {
        let series = rising_series();
        for (warm_up, expected) in [(5, vec![5]), (6, vec![])] {
            let report = check_lookahead(
                &Backtester::new(BacktestConfig::default()),
                &series,
                &BuyBudget::default(),
                warm_up,
                |_| unreachable!("no runtime is needed without a comparison"),
            )?;
            assert_eq!(report.checked_prefixes, expected);
            assert_eq!(report.comparisons, 0);
            assert!(report.divergence.is_none());
        }
        Ok(())
    }

    #[test]
    fn last_bar_is_explained_but_never_filled() -> Result<()> {
        let series = rising_series();
        let rule = dsl::parse(include_str!(
            "../../../examples/rules/close-above-open.json"
        ))
        .expect("valid example");
        let strategy = Strategy::Rule(rule);
        let bt = Backtester::new(BacktestConfig::default());
        let budget = BuyBudget::default();
        let run = StrategyRun::for_strategy(&strategy, bt.config.timeframe)?;
        let trace = bt.decision_trace(&series.bars, run, &budget)?;
        let decision = trace.last().unwrap();
        assert_eq!(decision.index, 4);
        assert!(matches!(decision.signal, Signal::Buy { .. }));
        assert_eq!(
            decision.explain,
            vec![
                ("entry.when".into(), Some(1.0)),
                ("entry.when.left".into(), Some(105.0)),
                ("entry.when.right".into(), Some(100.0))
            ]
        );
        let report = check_strategy_lookahead(&bt, &series, &budget, &strategy)?;
        assert!(report.divergence.is_none());
        Ok(())
    }

    #[test]
    fn sampling_is_sorted_unique_and_includes_last_two_lengths() {
        assert_eq!(prefix_lengths(5, 3), vec![3, 4, 5]);
        let lengths = prefix_lengths(4320, 20);
        assert_eq!(lengths.len(), 502);
        assert_eq!(lengths.first(), Some(&20));
        assert_eq!(lengths[lengths.len() - 2..], [4319, 4320]);
        assert!(lengths.windows(2).all(|pair| pair[0] < pair[1]));
        assert!(prefix_lengths(1, 1).is_empty());
        assert!(prefix_lengths(4320, 4321).is_empty());
    }
}
