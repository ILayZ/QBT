pub(crate) mod execution;

use crate::data::{Bar, PriceSeries, Timeframe};
use crate::metrics::{PerformanceMetrics, ProfitFactor, finite_ratio, xirr};
use crate::run::{ProgressUnit, RunProgress};
use crate::strategy::{BarContext, PortfolioView, PositionPolicy, Strategy, StrategyRuntime};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use execution::{ExecutionModel, OpenContext};
pub use execution::{ExecutionPolicy, Remainder};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use std::path::Path;
use tracing::{info, instrument};

/// A runtime with the account policies it trades under.
pub(crate) struct StrategyRun<'a> {
    name: &'a str,
    strategy: Option<&'a Strategy>,
    pub(crate) runtime: Box<dyn StrategyRuntime>,
    pub(crate) position_policy: PositionPolicy,
    pub(crate) allocation: Option<f64>,
}

impl<'a> StrategyRun<'a> {
    pub(crate) fn for_strategy(strategy: &'a Strategy, timeframe: Timeframe) -> Result<Self> {
        Ok(Self {
            name: strategy.name(),
            strategy: Some(strategy),
            runtime: strategy.runtime_for(timeframe)?,
            position_policy: strategy.position_policy(),
            allocation: strategy.daily_reserve(),
        })
    }

    pub(crate) fn benchmark(name: &'a str, runtime: Box<dyn StrategyRuntime>) -> Self {
        Self {
            name,
            strategy: None,
            runtime,
            position_policy: PositionPolicy::Accumulate,
            allocation: None,
        }
    }
}

/// A single buy lot with cost basis including fees (for FIFO P&L)
#[derive(Debug, Clone)]
pub(crate) struct Lot {
    quantity: f64,
    cost_per_unit: f64, // includes entry fee
    entry_time: chrono::DateTime<chrono::Utc>,
}

#[derive(Debug)]
pub(crate) struct Portfolio {
    pub(crate) cash: f64,
    lots: Vec<Lot>,
    pub(crate) position_quantity: f64,
}

impl Portfolio {
    pub(crate) fn new(cash: f64) -> Self {
        Self {
            cash,
            lots: Vec::new(),
            position_quantity: 0.0,
        }
    }

    fn buy(
        &mut self,
        quantity: f64,
        cost_per_unit: f64,
        entry_time: chrono::DateTime<chrono::Utc>,
    ) {
        self.lots.push(Lot {
            quantity,
            cost_per_unit,
            entry_time,
        });
        self.position_quantity += quantity;
    }

    fn sell(
        &mut self,
        quantity: f64,
        sell_price: f64,
        fee_rate: f64,
        exit_time: chrono::DateTime<chrono::Utc>,
        trades: &mut Vec<Trade>,
        lot_epsilon: f64,
    ) -> f64 {
        let mut remaining_to_sell = quantity;
        let mut remaining_lots = Vec::new();
        for lot in self.lots.drain(..) {
            if remaining_to_sell <= lot_epsilon {
                remaining_lots.push(lot);
                continue;
            }
            let take = lot.quantity.min(remaining_to_sell);
            let exit_fee_per_unit = sell_price * fee_rate;
            let net_sell_per_unit = sell_price - exit_fee_per_unit;
            let pnl = (net_sell_per_unit - lot.cost_per_unit) * take;
            trades.push(Trade {
                entry_time: lot.entry_time,
                exit_time: Some(exit_time),
                entry_price: lot.cost_per_unit,
                exit_price: Some(net_sell_per_unit),
                quantity: take,
                pnl: Some(pnl),
            });

            remaining_to_sell -= take;
            let lot_remain = lot.quantity - take;
            if lot_remain > lot_epsilon {
                remaining_lots.push(Lot {
                    quantity: lot_remain,
                    cost_per_unit: lot.cost_per_unit,
                    entry_time: lot.entry_time,
                });
            }
        }
        self.lots = remaining_lots;
        self.position_quantity = self.lots.iter().map(|lot| lot.quantity).sum();

        let proceeds = quantity * sell_price;
        let fee = proceeds * fee_rate;
        self.cash += proceeds - fee;
        fee
    }

    fn value_at(&self, price: f64) -> f64 {
        self.cash + self.position_quantity * price
    }
}

/// Backtest result for a single run
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BacktestResult {
    pub strategy_name: String,
    pub initial_capital: f64,
    pub final_value: f64,
    #[serde(default)]
    pub mean_asset_weight: Option<f64>,
    #[serde(default)]
    pub dip_reserve: Option<f64>,
    #[serde(default)]
    pub max_reserve_wait_hours: usize,
    #[serde(default)]
    pub skipped_buys: usize,
    #[serde(default)]
    pub below_minimum_buys: usize,
    pub total_return: f64, // percentage
    pub cagr: f64,         // annualized
    pub sharpe_ratio: Option<f64>,
    pub sortino_ratio: Option<f64>,
    pub calmar_ratio: Option<f64>,
    pub max_drawdown: f64,
    pub ulcer_index: f64,
    pub win_rate: Option<f64>, // fraction of profitable closed trades
    pub profit_factor: Option<ProfitFactor>,
    pub num_trades: usize,
    /// Full and partial buy and sell fills. Older serialized results may not record this count.
    #[serde(default)]
    pub executed_orders: Option<usize>,
    pub equity_curve: Vec<f64>,
    pub trade_log: Vec<Trade>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cash_flow_metrics: Option<CashFlowMetrics>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Trade {
    pub entry_time: chrono::DateTime<chrono::Utc>,
    pub exit_time: Option<chrono::DateTime<chrono::Utc>>,
    pub entry_price: f64,
    pub exit_price: Option<f64>,
    pub quantity: f64,
    pub pnl: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CashFlow {
    pub timestamp: DateTime<Utc>,
    pub amount: f64,
}

impl CashFlow {
    pub fn from_csv(path: &Path) -> Result<Vec<Self>> {
        let mut reader = csv::ReaderBuilder::new().flexible(true).from_path(path)?;
        ensure!(
            reader.headers()?.iter().eq(["timestamp", "amount"]),
            "Cash flow CSV must have header timestamp,amount"
        );
        reader
            .records()
            .enumerate()
            .map(|(index, record)| {
                let row = index + 2;
                let record =
                    record.with_context(|| format!("Cash flow row {row}: invalid CSV record"))?;
                ensure!(
                    record.len() <= 2,
                    "Cash flow row {row}: expected timestamp,amount"
                );
                let timestamp = record
                    .get(0)
                    .context("missing timestamp")
                    .and_then(crate::data::parse_timestamp_text)
                    .with_context(|| format!("Cash flow row {row}: invalid timestamp"))?;
                let amount = record
                    .get(1)
                    .context("missing amount")
                    .and_then(|amount| Ok(amount.trim().parse()?))
                    .with_context(|| format!("Cash flow row {row}: invalid amount"))?;
                Ok(Self { timestamp, amount })
            })
            .collect()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CashFlowMetrics {
    pub deposits: f64,
    pub withdrawals: f64,
    pub net_flow: f64,
    pub twr: f64,
    pub xirr: Option<f64>,
}

/// Backtest configuration
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BacktestConfig {
    pub initial_capital: f64,
    pub trading_fee: f64,    // e.g., 0.001 = 0.1%
    pub slippage: f64,       // e.g., 0.0005 = 0.05%
    pub risk_free_rate: f64, // annual, e.g., 0.03
    #[serde(default, skip_serializing_if = "ExecutionPolicy::is_default")]
    pub execution: ExecutionPolicy,
    #[serde(default, skip_serializing_if = "Timeframe::is_hourly")]
    pub timeframe: Timeframe,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub cash_flows: Vec<CashFlow>,
}

impl Default for BacktestConfig {
    fn default() -> Self {
        Self {
            initial_capital: 10_000.0,
            trading_fee: 0.001,
            slippage: 0.0005,
            risk_free_rate: 0.03,
            execution: ExecutionPolicy::default(),
            timeframe: Timeframe::default(),
            cash_flows: Vec::new(),
        }
    }
}

impl BacktestConfig {
    pub(crate) fn validate_account(&self) -> anyhow::Result<()> {
        if !self.initial_capital.is_finite() || self.initial_capital <= 0.0 {
            anyhow::bail!("Initial capital must be positive");
        }
        if !(0.0..1.0).contains(&self.trading_fee) {
            anyhow::bail!("Trading fee must be in [0, 1)");
        }
        if !(0.0..1.0).contains(&self.slippage) {
            anyhow::bail!("Slippage must be in [0, 1)");
        }
        self.execution.validate()
    }
}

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

#[derive(Debug, Clone, Default)]
pub struct Backtester {
    pub config: BacktestConfig,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct BuyBudget {
    pub daily_limit: Option<f64>,
    pub min_notional: Option<f64>,
    pub include_fees: bool,
    pub entry_amount: Option<f64>,
}

impl BuyBudget {
    pub(crate) fn validate(&self) -> anyhow::Result<()> {
        for value in [self.daily_limit, self.entry_amount, self.min_notional]
            .into_iter()
            .flatten()
        {
            anyhow::ensure!(
                value.is_finite() && value > 0.0,
                "Budget must be finite and positive"
            );
        }
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct OrderEvent {
    pub signal_time: chrono::DateTime<chrono::Utc>,
    pub execution_time: chrono::DateTime<chrono::Utc>,
    pub side: &'static str,
    pub status: &'static str,
    pub price: f64,
    pub quantity: f64,
    pub fee: f64,
    pub cash: f64,
}

pub(crate) fn validate_cash_flows(
    flows: &[CashFlow],
    series: &PriceSeries,
    trade_from: usize,
) -> Result<()> {
    for flow in flows {
        ensure!(
            flow.amount.is_finite() && flow.amount != 0.0,
            "Cash flow at {} must have a finite, non-zero amount",
            flow.timestamp
        );
    }
    ensure!(
        flows
            .windows(2)
            .all(|pair| pair[0].timestamp < pair[1].timestamp),
        "Cash flow timestamps must be strictly increasing"
    );
    for flow in flows {
        ensure!(
            flow.timestamp != series.bars[trade_from].timestamp,
            "Cash flow at {} does not match an execution bar: the first bar is the initial valuation",
            flow.timestamp
        );
        ensure!(
            series.bars[trade_from + 1..]
                .binary_search_by_key(&flow.timestamp, |bar| bar.timestamp)
                .is_ok(),
            "Cash flow at {} does not match an execution bar",
            flow.timestamp
        );
    }
    Ok(())
}

impl Backtester {
    pub fn new(config: BacktestConfig) -> Self {
        Self { config }
    }

    #[instrument(skip_all)]
    pub fn run(&self, series: &PriceSeries, strategy: &Strategy) -> Result<BacktestResult> {
        self.run_with_budget(series, strategy, &BuyBudget::default(), |_| Ok(()))
    }

    pub fn run_with_budget(
        &self,
        series: &PriceSeries,
        strategy: &Strategy,
        budget: &BuyBudget,
        record: impl FnMut(OrderEvent) -> Result<()>,
    ) -> Result<BacktestResult> {
        self.run_with_bar_progress(series, strategy, budget, record, |_| {})
    }

    pub(crate) fn run_with_bar_progress(
        &self,
        series: &PriceSeries,
        strategy: &Strategy,
        budget: &BuyBudget,
        record: impl FnMut(OrderEvent) -> Result<()>,
        progress: impl FnMut(usize),
    ) -> Result<BacktestResult> {
        self.run_with_runtime(
            series,
            StrategyRun::for_strategy(strategy, self.config.timeframe)?,
            budget,
            0,
            record,
            progress,
        )
    }

    pub(crate) fn run_with_runtime(
        &self,
        series: &PriceSeries,
        run: StrategyRun<'_>,
        budget: &BuyBudget,
        trade_from: usize,
        mut record: impl FnMut(OrderEvent) -> Result<()>,
        mut progress: impl FnMut(usize),
    ) -> Result<BacktestResult> {
        budget.validate()?;
        self.config.validate_account()?;
        let timeframe = self.config.timeframe;
        series.validate_with(timeframe)?;
        ensure!(
            trade_from < series.len(),
            "Trade offset exceeds series length"
        );
        validate_cash_flows(&self.config.cash_flows, series, trade_from)?;
        let mut sim = Simulation::new(
            &self.config,
            run,
            budget,
            trade_from,
            &series.bars[trade_from],
        )?;

        info!(symbol = %series.symbol, strategy = sim.name, bars = series.len(), "Starting backtest");
        let total = series.len() - trade_from;
        let interval = total.div_ceil(100);
        sim.progress = Some(SimulationProgress {
            total,
            interval,
            next_report: interval,
        });
        progress(0);
        // A close signal can only fill at the following open. Mark each bar at its close.
        for signal_index in 0..series.len().saturating_sub(1) {
            sim.step(&series.bars, signal_index, &mut record)?;
            if signal_index >= trade_from {
                sim.report_progress(&mut progress);
            }
        }
        let metrics = sim.result();
        info!(
            final_value = metrics.final_value,
            total_return = metrics.total_return,
            sharpe = metrics.sharpe_ratio,
            "Backtest complete"
        );
        progress(total);
        Ok(metrics)
    }

    pub(crate) fn decision_trace(
        &self,
        bars: &[Bar],
        mut run: StrategyRun<'_>,
        budget: &BuyBudget,
    ) -> Result<Vec<crate::diagnostics::Decision>> {
        // This is a diagnostic probe, not the production causal view. The reference
        // exposes the whole input, and each independent rerun only its own prefix.
        // Execution still uses the next open inside that run's actual input.
        run.runtime.set_explain(true);
        let mut sim = Simulation::new(&self.config, run, budget, 0, &bars[0])?;
        let mut decisions = Vec::with_capacity(bars.len());
        let last = bars.len() - 1;
        for index in 0..last {
            sim.step_with_signal(
                bars,
                index,
                bars,
                |_| Ok(()),
                |signal, runtime| {
                    decisions.push(crate::diagnostics::Decision {
                        index,
                        timestamp: bars[index].timestamp,
                        signal,
                        explain: runtime.explain(),
                    });
                },
            )?;
        }
        let context = BarContext {
            bars,
            index: last,
            portfolio: PortfolioView {
                cash: sim.portfolio.cash,
                position_quantity: sim.portfolio.position_quantity,
            },
        };
        let signal = sim.runtime.on_bar(&context);
        decisions.push(crate::diagnostics::Decision {
            index: last,
            timestamp: bars[last].timestamp,
            signal,
            explain: sim.runtime.explain(),
        });
        Ok(decisions)
    }

    /// Run multiple parameter sets in parallel
    pub fn run_parallel(
        &self,
        series: &PriceSeries,
        strategies: &[Strategy],
    ) -> Result<Vec<BacktestResult>> {
        strategies.par_iter().map(|s| self.run(series, s)).collect()
    }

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

struct SimulationProgress {
    total: usize,
    interval: usize,
    next_report: usize,
}

pub(crate) struct Simulation {
    config: BacktestConfig,
    budget: BuyBudget,
    name: String,
    runtime: Box<dyn StrategyRuntime>,
    position_policy: PositionPolicy,
    allocation: Option<f64>,
    model: Box<dyn ExecutionModel>,
    portfolio: Portfolio,
    trade_from: usize,
    first_timestamp: DateTime<Utc>,
    last_timestamp: DateTime<Utc>,
    equity: Vec<f64>,
    trades: Vec<Trade>,
    adjusted_returns: Vec<f64>,
    flow_cursor: usize,
    executed_orders: usize,
    skipped_buys: usize,
    below_minimum_buys: usize,
    weight_sum: f64,
    weight_count: usize,
    waiting: usize,
    max_waiting: usize,
    progress: Option<SimulationProgress>,
}

impl Simulation {
    pub(crate) fn new(
        config: &BacktestConfig,
        run: StrategyRun<'_>,
        budget: &BuyBudget,
        trade_from: usize,
        first_bar: &Bar,
    ) -> Result<Self> {
        budget.validate()?;
        config.validate_account()?;
        let StrategyRun {
            name,
            strategy,
            mut runtime,
            position_policy,
            allocation,
        } = run;
        runtime.set_schedule_offset(trade_from);
        if let Some(strategy) = strategy {
            strategy.validate_runtime_for(config.timeframe)?;
        }
        if let (None, Some(allocation)) = (strategy, allocation) {
            ensure!(
                allocation.is_finite() && allocation > 0.0,
                "Daily allocation must be finite and positive"
            );
        }
        let model = config.execution.build(
            config.trading_fee,
            config.slippage,
            allocation,
            config.initial_capital,
            first_bar.timestamp.date_naive(),
        );
        Ok(Self {
            config: config.clone(),
            budget: budget.clone(),
            name: name.to_owned(),
            runtime,
            position_policy,
            allocation,
            model,
            portfolio: Portfolio::new(config.initial_capital),
            trade_from,
            first_timestamp: first_bar.timestamp,
            last_timestamp: first_bar.timestamp,
            equity: vec![config.initial_capital],
            trades: Vec::new(),
            adjusted_returns: Vec::new(),
            flow_cursor: 0,
            executed_orders: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            weight_sum: 0.0,
            weight_count: 1,
            waiting: 0,
            max_waiting: 0,
            progress: None,
        })
    }

    pub(crate) fn step(
        &mut self,
        bars: &[Bar],
        signal_index: usize,
        record: impl FnMut(OrderEvent) -> Result<()>,
    ) -> Result<()> {
        self.step_with_signal(
            bars,
            signal_index,
            &bars[..=signal_index],
            record,
            |_, _| {},
        )
    }

    fn step_with_signal(
        &mut self,
        bars: &[Bar],
        signal_index: usize,
        decision_bars: &[Bar],
        mut record: impl FnMut(OrderEvent) -> Result<()>,
        observe: impl FnOnce(crate::strategy::Signal, &dyn StrategyRuntime),
    ) -> Result<()> {
        let Self {
            config,
            budget,
            runtime,
            position_policy,
            model,
            portfolio,
            trade_from,
            last_timestamp,
            equity,
            trades,
            adjusted_returns,
            flow_cursor,
            executed_orders,
            skipped_buys,
            below_minimum_buys,
            weight_sum,
            weight_count,
            waiting,
            max_waiting,
            ..
        } = self;
        let flows = &config.cash_flows;
        let minimum = budget.min_notional.unwrap_or(0.0);
        let mut record = |order: OrderEvent| {
            *executed_orders += usize::from(matches!(order.status, "filled" | "partial"));
            record(order)
        };
        let position_view = PortfolioView {
            cash: portfolio.cash,
            position_quantity: portfolio.position_quantity,
        };
        let context = BarContext {
            bars: decision_bars,
            index: signal_index,
            portfolio: position_view,
        };
        let signal = runtime.on_bar(&context);
        observe(signal, runtime.as_ref());
        if signal_index < *trade_from {
            return Ok(());
        }
        let bar = &bars[signal_index + 1];
        let cash_before_flow = portfolio.cash;
        let mut applied_flow = 0.0;
        if let Some(flow) = flows
            .get(*flow_cursor)
            .filter(|flow| flow.timestamp == bar.timestamp)
        {
            *flow_cursor += 1;
            applied_flow = flow.amount;
            ensure!(
                -applied_flow <= portfolio.cash,
                "Withdrawal of {} at {} exceeds cash {}",
                -applied_flow,
                flow.timestamp,
                portfolio.cash
            );
            portfolio.cash += applied_flow;
            ensure!(
                portfolio.cash.is_finite(),
                "Cash flow at {} makes cash non-finite",
                flow.timestamp
            );
            record(OrderEvent {
                signal_time: flow.timestamp,
                execution_time: flow.timestamp,
                side: if applied_flow > 0.0 {
                    "deposit"
                } else {
                    "withdrawal"
                },
                status: "external",
                price: 0.0,
                quantity: applied_flow.abs(),
                fee: 0.0,
                cash: portfolio.cash,
            })?;
        }
        let outcome = model.on_open(
            signal,
            &OpenContext {
                signal_bar: &bars[signal_index],
                exec_bar: bar,
                budget,
                minimum,
                cash_before_flow,
                cap_reserve_by_cash: !flows.is_empty(),
                position_policy: *position_policy,
            },
            portfolio,
            trades,
            &mut record,
        )?;
        *skipped_buys += outcome.skipped_buys;
        *below_minimum_buys += outcome.below_minimum_buys;
        if model.reserve() > 0.0 && !outcome.dip_filled {
            *waiting += 1;
            *max_waiting = (*max_waiting).max(*waiting);
        } else {
            *waiting = 0;
        }
        let asset_value = portfolio.position_quantity * bar.close;
        let value = portfolio.value_at(bar.close);
        if flows.is_empty() || value != 0.0 {
            *weight_sum += asset_value / value;
            *weight_count += 1;
        }
        if !flows.is_empty() {
            let denominator = equity.last().unwrap() + applied_flow;
            // An unfunded account earns no return until it is funded again.
            adjusted_returns.push(if denominator == 0.0 && value == 0.0 {
                0.0
            } else {
                value / denominator - 1.0
            });
        }
        equity.push(value);
        *last_timestamp = bar.timestamp;
        Ok(())
    }

    fn report_progress(&mut self, report: &mut impl FnMut(usize)) {
        if let Some(progress) = &mut self.progress {
            let completed = self.equity.len();
            if completed >= progress.next_report && completed < progress.total {
                report(completed);
                progress.next_report = completed + progress.interval;
            }
        }
    }

    pub(crate) fn account_snapshot(&self) -> (f64, f64, f64) {
        (
            self.portfolio.cash,
            self.portfolio.position_quantity,
            *self.equity.last().unwrap(),
        )
    }

    pub(crate) fn result(&self) -> BacktestResult {
        let flows = &self.config.cash_flows;
        let timeframe = self.config.timeframe;
        let mut metrics = calculate_metrics(
            &self.equity,
            &self.trades,
            self.config.risk_free_rate,
            timeframe.bars_per_year(),
            (!flows.is_empty()).then_some(self.adjusted_returns.as_slice()),
        );
        if !flows.is_empty() {
            let start = self.first_timestamp;
            let years = |timestamp: DateTime<Utc>| {
                (timestamp - start).num_seconds() as f64 / (365.0 * 86_400.0)
            };
            let mut investor = vec![(0.0, -metrics.initial_capital)];
            investor.extend(
                flows
                    .iter()
                    .map(|flow| (years(flow.timestamp), -flow.amount)),
            );
            investor.push((years(self.last_timestamp), metrics.final_value));
            let deposits = flows
                .iter()
                .filter(|flow| flow.amount > 0.0)
                .map(|flow| flow.amount)
                .sum::<f64>();
            let withdrawals = flows
                .iter()
                .filter(|flow| flow.amount < 0.0)
                .map(|flow| -flow.amount)
                .sum::<f64>();
            metrics.cash_flow_metrics = Some(CashFlowMetrics {
                deposits,
                withdrawals,
                net_flow: deposits - withdrawals,
                twr: self
                    .adjusted_returns
                    .iter()
                    .map(|ret| 1.0 + ret)
                    .product::<f64>()
                    - 1.0,
                xirr: xirr(&investor),
            });
        }
        metrics.dip_reserve = self.allocation.map(|_| self.model.reserve());
        metrics.max_reserve_wait_hours = self.max_waiting * timeframe.seconds() as usize / 3_600;
        metrics.mean_asset_weight = Some(self.weight_sum / self.weight_count as f64);
        metrics.skipped_buys = self.skipped_buys;
        metrics.below_minimum_buys = self.below_minimum_buys;
        metrics.executed_orders = Some(self.executed_orders);
        metrics.strategy_name = self.name.clone();

        metrics
    }
}

pub(crate) fn calculate_metrics(
    equity: &[f64],
    trades: &[Trade],
    risk_free_rate: f64,
    bars_per_year: f64,
    adjusted_returns: Option<&[f64]>,
) -> BacktestResult {
    let pnls: Vec<_> = trades.iter().filter_map(|t| t.pnl).collect();
    let metrics = if let Some(returns) = adjusted_returns {
        let mut index = vec![1.0];
        for ret in returns {
            index.push(index.last().unwrap() * (1.0 + ret));
        }
        let mut metrics =
            PerformanceMetrics::calculate(&index, returns, risk_free_rate, bars_per_year, &pnls);
        (metrics.total_return, metrics.cagr) = crate::metrics::equity_return(equity, bars_per_year);
        metrics
    } else {
        let returns: Vec<_> = equity.windows(2).map(|w| w[1] / w[0] - 1.0).collect();
        PerformanceMetrics::calculate(equity, &returns, risk_free_rate, bars_per_year, &pnls)
    };

    BacktestResult {
        strategy_name: String::new(),
        initial_capital: equity[0],
        final_value: *equity.last().unwrap(),
        mean_asset_weight: None,
        dip_reserve: None,
        max_reserve_wait_hours: 0,
        skipped_buys: 0,
        below_minimum_buys: 0,
        total_return: metrics.total_return,
        cagr: metrics.cagr,
        sharpe_ratio: metrics.sharpe_ratio,
        sortino_ratio: metrics.sortino_ratio,
        calmar_ratio: metrics.calmar_ratio,
        max_drawdown: metrics.max_drawdown,
        ulcer_index: metrics.ulcer_index,
        win_rate: metrics.win_rate,
        profit_factor: metrics.profit_factor,
        num_trades: metrics.num_trades,
        executed_orders: None,
        equity_curve: equity.to_vec(),
        trade_log: trades.to_vec(),
        cash_flow_metrics: None,
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod optimization_tests;
