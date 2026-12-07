use super::{
    BacktestResult, Backtester, BuyBudget, StrategyRun, TRACE_TARGET, validate_cash_flows,
};
use crate::data::PriceSeries;
use crate::metrics::finite_ratio;
use crate::run::{ProgressUnit, RunProgress};
use crate::strategy::Strategy;
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use tracing::info;

/// Fixed-parameter window evaluation
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WalkForwardConfig {
    pub train_months: u32,
    pub test_months: u32,
    pub step_months: u32,
}

impl Default for WalkForwardConfig {
    fn default() -> Self {
        Self {
            train_months: 12,
            test_months: 6,
            step_months: 6,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WindowBounds {
    pub history_start: chrono::DateTime<chrono::Utc>,
    pub test_start: chrono::DateTime<chrono::Utc>,
    pub test_last: chrono::DateTime<chrono::Utc>,
}

/// Walk-forward result
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WalkForwardResult {
    #[serde(default)]
    pub bounds: Vec<WindowBounds>,
    pub out_of_sample_results: Vec<BacktestResult>,
    /// Arithmetic mean of independent window returns (legacy field name).
    pub total_oos_return: f64,
    /// Arithmetic mean over windows with a defined Sharpe ratio.
    pub avg_oos_sharpe: Option<f64>,
    pub consistency: f64, // % of OOS periods with positive return
}

#[derive(Debug, Serialize)]
pub struct SelectedTrial {
    pub trial: usize,
    pub parameters: std::collections::BTreeMap<String, serde_json::Value>,
}

#[derive(Debug, Serialize)]
pub struct CandidateScore {
    pub id: usize,
    pub parameters: std::collections::BTreeMap<String, serde_json::Value>,
    pub score: Option<f64>,
    pub error: Option<String>,
}

#[derive(Debug)]
pub struct WindowOptimization {
    pub selected: SelectedTrial,
    pub candidates: Vec<CandidateScore>,
}

#[derive(Debug)]
pub struct OptimizedWalkForward {
    pub result: WalkForwardResult,
    pub optimization: Vec<WindowOptimization>,
}

impl Backtester {
    /// Walk-forward analysis
    pub fn walk_forward(
        &self,
        series: &PriceSeries,
        strategy_factory: impl Fn(u32, u32) -> Strategy + Send + Sync,
        wf_config: &WalkForwardConfig,
    ) -> Result<WalkForwardResult> {
        self.walk_forward_with_budget(series, strategy_factory, wf_config, &BuyBudget::default())
    }

    pub fn walk_forward_with_budget(
        &self,
        series: &PriceSeries,
        strategy_factory: impl Fn(u32, u32) -> Strategy + Send + Sync,
        wf_config: &WalkForwardConfig,
        budget: &BuyBudget,
    ) -> Result<WalkForwardResult> {
        self.walk_forward_with_progress(series, strategy_factory, wf_config, budget, |_| {})
    }

    /// Evaluate each test window and report measured completed windows.
    pub fn walk_forward_with_progress(
        &self,
        series: &PriceSeries,
        strategy_factory: impl Fn(u32, u32) -> Strategy + Send + Sync,
        wf_config: &WalkForwardConfig,
        budget: &BuyBudget,
        progress: impl FnMut(RunProgress),
    ) -> Result<WalkForwardResult> {
        self.walk_forward_selected(
            series,
            |_, train_end, test_end| Ok(strategy_factory(train_end as u32, test_end as u32)),
            wf_config,
            budget,
            progress,
        )
    }

    pub fn walk_forward_optimized(
        series: &PriceSeries,
        wf_config: &WalkForwardConfig,
        search: &crate::search::SearchSpec,
        progress: impl FnMut(RunProgress),
    ) -> Result<OptimizedWalkForward> {
        let backtester = Self::new(search.config.clone());
        let mut optimization = Vec::new();
        let result = backtester.walk_forward_selected(
            series,
            |start, train_end, _| {
                let fold = optimization.len() + 1;
                let train = PriceSeries {
                    symbol: series.symbol.clone(),
                    bars: series.bars[start..train_end].to_vec(),
                };
                let mut train_backtester = backtester.clone();
                train_backtester.config.cash_flows.retain(|flow| {
                    flow.timestamp > train.bars[0].timestamp
                        && flow.timestamp <= train.bars[train.len() - 1].timestamp
                });
                let outcome = crate::search::run_trials(search, 1, |strategy| {
                    train_backtester.run_with_budget(&train, strategy, &search.budget, |_| Ok(()))
                })
                .with_context(|| format!("Fold {fold}: search failed"))?;
                let best = outcome.best.with_context(|| {
                    format!(
                        "Fold {fold}: no candidate has a defined {}",
                        search.objective.metric.as_str()
                    )
                })?;
                let trial = &outcome.trials[best];
                let strategy = trial
                    .strategy
                    .clone()
                    .context("Selected trial has no strategy")?;
                let selected = SelectedTrial {
                    trial: trial.id,
                    parameters: trial.parameters.clone(),
                };
                let candidates = outcome
                    .trials
                    .into_iter()
                    .map(|trial| CandidateScore {
                        id: trial.id,
                        parameters: trial.parameters,
                        score: trial.score,
                        error: trial.error,
                    })
                    .collect();
                optimization.push(WindowOptimization {
                    selected,
                    candidates,
                });
                Ok(strategy)
            },
            wf_config,
            &search.budget,
            progress,
        )?;
        Ok(OptimizedWalkForward {
            result,
            optimization,
        })
    }

    fn walk_forward_selected(
        &self,
        series: &PriceSeries,
        mut select: impl FnMut(usize, usize, usize) -> Result<Strategy>,
        wf_config: &WalkForwardConfig,
        budget: &BuyBudget,
        mut progress: impl FnMut(RunProgress),
    ) -> Result<WalkForwardResult> {
        // CF-017: Validate walk-forward config at engine boundary
        if wf_config.train_months == 0 {
            anyhow::bail!("Walk-forward train_months must be positive");
        }
        if wf_config.test_months == 0 {
            anyhow::bail!("Walk-forward test_months must be positive");
        }
        if wf_config.step_months == 0 {
            anyhow::bail!("Walk-forward step_months must be positive");
        }
        let timeframe = self.config.timeframe;
        series.validate_with(timeframe)?;

        info!(
            target: TRACE_TARGET,
            train_months = wf_config.train_months,
            test_months = wf_config.test_months,
            "Starting walk-forward analysis"
        );

        let total_bars = series.len();
        if total_bars > 0 {
            validate_cash_flows(&self.config.cash_flows, series, 0)?;
        }
        let bars_per_month = 30 * timeframe.bars_per_day() as usize;
        let train_bars = (wf_config.train_months as usize).saturating_mul(bars_per_month);
        let test_bars = (wf_config.test_months as usize).saturating_mul(bars_per_month);
        let step_bars = (wf_config.step_months as usize).saturating_mul(bars_per_month);

        if train_bars == 0 || test_bars == 0 || step_bars == 0 {
            anyhow::bail!(
                "Computed window sizes are zero; check train/test/step months and bar frequency"
            );
        }

        let window_bars = train_bars.saturating_add(test_bars);
        anyhow::ensure!(
            window_bars <= total_bars,
            "Insufficient data for walk-forward with current window sizes"
        );
        let total = (total_bars - window_bars) / step_bars + 1;
        for flow in &self.config.cash_flows {
            let index = series
                .bars
                .partition_point(|bar| bar.timestamp < flow.timestamp);
            let latest_window = index
                .checked_sub(train_bars + 1)
                .map(|offset| (offset / step_bars).min(total - 1));
            ensure!(
                latest_window.is_some_and(|window| index < window * step_bars + window_bars),
                "Cash flow at {} does not match an execution bar in any walk-forward test window",
                flow.timestamp
            );
        }
        let mut report_windows = |completed| {
            progress(RunProgress {
                unit: ProgressUnit::Windows,
                completed,
                total,
            })
        };
        report_windows(0);
        let mut bounds = Vec::new();
        let mut oos_results: Vec<BacktestResult> = Vec::new();

        for start in (0..total).map(|index| index * step_bars) {
            let train_end = start + train_bars;
            let test_end = start + train_bars + test_bars;

            // Resolve the strategy for this window before evaluating it.
            let strategy = select(start, train_end, test_end)?;

            // Warm strategy state on the train window, but trade only the test window.
            let window_bars = series.bars[start..test_end].to_vec();
            let window_series = crate::data::PriceSeries {
                symbol: series.symbol.clone(),
                bars: window_bars,
            };
            let mut window_backtester;
            let backtester = if self.config.cash_flows.is_empty() {
                self
            } else {
                window_backtester = self.clone();
                let flows = &self.config.cash_flows;
                let start = flows
                    .partition_point(|flow| flow.timestamp <= series.bars[train_end].timestamp);
                let end = flows
                    .partition_point(|flow| flow.timestamp <= series.bars[test_end - 1].timestamp);
                window_backtester.config.cash_flows = flows[start..end].to_vec();
                &window_backtester
            };
            let oos_result = backtester.run_with_runtime(
                &window_series,
                StrategyRun::for_strategy(&strategy, timeframe)?,
                budget,
                train_bars,
                |_| Ok(()),
                |_| {},
            )?;
            bounds.push(WindowBounds {
                history_start: series.bars[start].timestamp,
                test_start: series.bars[train_end].timestamp,
                test_last: series.bars[test_end - 1].timestamp,
            });
            oos_results.push(oos_result);

            report_windows(oos_results.len());
        }

        let total_oos_return: f64 =
            oos_results.iter().map(|r| r.total_return).sum::<f64>() / oos_results.len() as f64;
        let (sharpe_sum, sharpe_count) = oos_results
            .iter()
            .filter_map(|r| r.sharpe_ratio)
            .fold((0.0, 0), |(sum, count), ratio| (sum + ratio, count + 1));
        let avg_oos_sharpe = finite_ratio(sharpe_sum, sharpe_count as f64);
        let consistency = oos_results.iter().filter(|r| r.total_return > 0.0).count() as f64
            / oos_results.len() as f64;

        info!(
            target: TRACE_TARGET,
            oos_periods = oos_results.len(),
            total_return = total_oos_return,
            avg_sharpe = avg_oos_sharpe,
            consistency = consistency,
            "Walk-forward complete"
        );

        Ok(WalkForwardResult {
            bounds,
            out_of_sample_results: oos_results,
            total_oos_return,
            avg_oos_sharpe,
            consistency,
        })
    }
}
