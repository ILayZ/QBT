pub(crate) mod execution;

use crate::data::{PriceSeries, Timeframe};
use crate::metrics::{PerformanceMetrics, ProfitFactor, finite_ratio};
use crate::run::{ProgressUnit, RunProgress};
use crate::strategy::{BarContext, PortfolioView, PositionPolicy, Strategy, StrategyRuntime};
use anyhow::Result;
use execution::OpenContext;
pub use execution::{ExecutionPolicy, Remainder};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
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
        let StrategyRun {
            name: strategy_name,
            strategy,
            mut runtime,
            position_policy,
            allocation,
        } = run;
        runtime.set_schedule_offset(trade_from);
        let timeframe = self.config.timeframe;
        series.validate_with(timeframe)?;
        anyhow::ensure!(
            trade_from < series.len(),
            "Trade offset exceeds series length"
        );
        if let Some(strategy) = strategy {
            strategy.validate_runtime_for(timeframe)?;
        }

        info!(
            symbol = %series.symbol,
            strategy = strategy_name,
            bars = series.len(),
            "Starting backtest"
        );

        if let (None, Some(allocation)) = (strategy, allocation) {
            anyhow::ensure!(
                allocation.is_finite() && allocation > 0.0,
                "Daily allocation must be finite and positive"
            );
        }
        let mut waiting = 0;
        let mut max_waiting = 0;
        let total = series.len() - trade_from;
        let interval = total.div_ceil(100);
        let mut next_report = interval;
        progress(0);
        let mut portfolio = Portfolio::new(self.config.initial_capital);
        let mut equity = vec![portfolio.cash];
        let mut trades = Vec::new();
        let mut executed_orders = 0;
        let mut record = |order: OrderEvent| {
            executed_orders += usize::from(matches!(order.status, "filled" | "partial"));
            record(order)
        };

        let minimum = budget.min_notional.unwrap_or(0.0);
        let mut weight_sum = 0.0;
        let mut skipped_buys = 0;
        let mut below_minimum_buys = 0;
        let mut model = self.config.execution.build(
            self.config.trading_fee,
            self.config.slippage,
            allocation,
            self.config.initial_capital,
            series.bars[trade_from].timestamp.date_naive(),
        );

        // A close signal can only fill at the following open. Mark each bar at its close.
        for (signal_index, pair) in series.bars.windows(2).enumerate() {
            let position_view = PortfolioView {
                cash: portfolio.cash,
                position_quantity: portfolio.position_quantity,
            };
            let context = BarContext {
                bars: &series.bars[..=signal_index],
                index: signal_index,
                portfolio: position_view,
            };
            let signal = runtime.on_bar(&context);
            if signal_index < trade_from {
                continue;
            }
            let bar = &pair[1];
            let outcome = model.on_open(
                signal,
                &OpenContext {
                    signal_bar: &pair[0],
                    exec_bar: bar,
                    budget,
                    minimum,
                    position_policy,
                },
                &mut portfolio,
                &mut trades,
                &mut record,
            )?;
            skipped_buys += outcome.skipped_buys;
            below_minimum_buys += outcome.below_minimum_buys;
            if model.reserve() > 0.0 && !outcome.dip_filled {
                waiting += 1;
                max_waiting = max_waiting.max(waiting);
            } else {
                waiting = 0;
            }
            let asset_value = portfolio.position_quantity * bar.close;
            let value = portfolio.value_at(bar.close);
            weight_sum += asset_value / value;
            equity.push(value);
            if equity.len() >= next_report && equity.len() < total {
                progress(equity.len());
                next_report = equity.len() + interval;
            }
        }

        let mut metrics = calculate_metrics(
            &equity,
            &trades,
            self.config.risk_free_rate,
            timeframe.bars_per_year(),
        );
        metrics.dip_reserve = allocation.map(|_| model.reserve());
        metrics.max_reserve_wait_hours = max_waiting * timeframe.seconds() as usize / 3_600;
        metrics.mean_asset_weight = Some(weight_sum / equity.len() as f64);
        metrics.skipped_buys = skipped_buys;
        metrics.below_minimum_buys = below_minimum_buys;
        metrics.executed_orders = Some(executed_orders);
        metrics.strategy_name = strategy_name.to_string();

        info!(
            final_value = metrics.final_value,
            total_return = metrics.total_return,
            sharpe = metrics.sharpe_ratio,
            "Backtest complete"
        );

        progress(total);
        Ok(metrics)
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
            let strategy = strategy_factory(train_end as u32, test_end as u32);

            // Warm strategy state on the train window, but trade only the test window.
            let window_bars = series.bars[start..test_end].to_vec();
            let window_series = crate::data::PriceSeries {
                symbol: series.symbol.clone(),
                bars: window_bars,
            };
            let oos_result = self.run_with_runtime(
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

pub(crate) fn calculate_metrics(
    equity: &[f64],
    trades: &[Trade],
    risk_free_rate: f64,
    bars_per_year: f64,
) -> BacktestResult {
    let returns: Vec<_> = equity.windows(2).map(|w| w[1] / w[0] - 1.0).collect();
    let pnls: Vec<_> = trades.iter().filter_map(|t| t.pnl).collect();
    let metrics =
        PerformanceMetrics::calculate(equity, &returns, risk_free_rate, bars_per_year, &pnls);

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
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::Bar;
    use chrono::{TimeZone, Utc};

    fn make_series(prices: Vec<f64>) -> PriceSeries {
        make_series_with(prices, Timeframe::H1)
    }

    fn make_series_with(prices: Vec<f64>, timeframe: Timeframe) -> PriceSeries {
        let bars: Vec<Bar> = prices
            .iter()
            .enumerate()
            .map(|(i, p)| Bar {
                timestamp: Utc
                    .timestamp_opt(i as i64 * timeframe.seconds(), 0)
                    .unwrap(),
                open: *p,
                high: *p,
                low: *p,
                close: *p,
                volume: 1000.0,
            })
            .collect();
        PriceSeries {
            symbol: "TEST".into(),
            bars,
        }
    }

    #[test]
    fn serializes_only_non_hourly_timeframes() -> Result<()> {
        let mut json = serde_json::to_value(BacktestConfig::default())?;
        assert!(json.get("timeframe").is_none());
        let legacy: BacktestConfig = serde_json::from_value(json.clone())?;
        assert_eq!(legacy.timeframe, Timeframe::H1);

        json["timeframe"] = serde_json::json!("1h");
        let hourly: BacktestConfig = serde_json::from_value(json)?;
        assert!(serde_json::to_value(hourly)?.get("timeframe").is_none());

        let quarter_hourly = BacktestConfig {
            timeframe: Timeframe::M15,
            ..legacy
        };
        let json = serde_json::to_value(quarter_hourly)?;
        assert_eq!(json["timeframe"], "15m");
        assert_eq!(
            serde_json::from_value::<BacktestConfig>(json)?.timeframe,
            Timeframe::M15
        );
        Ok(())
    }

    #[test]
    fn annualizes_daily_returns_using_365_bars() -> Result<()> {
        let series = make_series_with((100..190).map(f64::from).collect(), Timeframe::D1);
        let strategy = Strategy::DCA {
            interval_hours: 24,
            amount: 10.0,
        };
        let bt = Backtester::new(BacktestConfig {
            timeframe: Timeframe::D1,
            ..Default::default()
        });
        let result = bt.run(&series, &strategy)?;
        let equity = result.equity_curve;
        let expected =
            (equity.last().unwrap() / equity[0]).powf(365.0 / (equity.len() - 1) as f64) - 1.0;
        assert!(expected > 0.0);
        assert!((result.cagr - expected).abs() < 1e-12);
        Ok(())
    }

    #[test]
    fn converts_dca_hours_on_four_hour_bars() -> Result<()> {
        let series = make_series_with(vec![100.0; 30], Timeframe::H4);
        let bt = Backtester::new(BacktestConfig {
            timeframe: Timeframe::H4,
            ..Default::default()
        });
        let daily = Strategy::DCA {
            interval_hours: 24,
            amount: 10.0,
        };
        assert_eq!(bt.run(&series, &daily)?.executed_orders, Some(5));

        let hourly = Strategy::DCA {
            interval_hours: 1,
            amount: 10.0,
        };
        let error = bt.run(&series, &hourly).unwrap_err();
        assert_eq!(
            error.to_string(),
            "DCA interval of 1 h is not a whole number of 4h bars"
        );
        Ok(())
    }

    #[test]
    fn dip_lookback_uses_bars_and_reserve_wait_uses_hours() -> Result<()> {
        let series = make_series_with(vec![100.0; 10], Timeframe::M15);
        let strategy = Strategy::DipDCA {
            daily_allocation: 10.0,
            lookback_hours: 1,
            drop_fraction: 0.05,
        };
        let bt = Backtester::new(BacktestConfig {
            timeframe: Timeframe::M15,
            ..Default::default()
        });
        let result = bt.run(&series, &strategy)?;
        assert_eq!(result.executed_orders, Some(0));
        assert_eq!(result.max_reserve_wait_hours, 2);

        let series = make_series_with(vec![100.0, 100.0, 100.0, 90.0, 90.0], Timeframe::M15);
        let result = bt.run(&series, &strategy)?;
        assert_eq!(result.executed_orders, Some(1));
        Ok(())
    }

    #[test]
    fn daily_budget_uses_utc_execution_dates_on_quarter_hour_bars() -> Result<()> {
        let mut series = make_series_with(vec![100.0; 189], Timeframe::M15);
        for bar in &mut series.bars {
            bar.timestamp += chrono::Duration::minutes(45);
        }
        let strategy = Strategy::DCA {
            interval_hours: 1,
            amount: 10.0,
        };
        let bt = Backtester::new(BacktestConfig {
            timeframe: Timeframe::M15,
            trading_fee: 0.0,
            slippage: 0.0,
            ..Default::default()
        });
        let budget = BuyBudget {
            daily_limit: Some(15.0),
            ..Default::default()
        };
        let mut fills = Vec::new();
        bt.run_with_budget(&series, &strategy, &budget, |event| {
            if event.side == "buy" && event.status == "filled" {
                fills.push((event.execution_time, event.quantity * event.price));
            }
            Ok(())
        })?;
        assert_eq!(
            fills,
            [(1, 10.0), (2, 5.0), (24, 10.0), (25, 5.0)]
                .map(|(hour, amount)| (Utc.timestamp_opt(hour * 3_600, 0).unwrap(), amount))
        );
        Ok(())
    }

    #[test]
    fn walk_forward_uses_30_daily_bars_per_month() -> Result<()> {
        let mut series = make_series_with(vec![100.0; 90], Timeframe::D1);
        let bt = Backtester::new(BacktestConfig {
            timeframe: Timeframe::D1,
            ..Default::default()
        });
        let strategy = |_, _| Strategy::DCA {
            interval_hours: 24,
            amount: 10.0,
        };
        let config = WalkForwardConfig {
            train_months: 1,
            test_months: 1,
            step_months: 1,
        };
        let result = bt.walk_forward(&series, strategy, &config)?;
        assert_eq!(result.out_of_sample_results.len(), 2);
        assert_eq!(result.bounds[0].test_start, series.bars[30].timestamp);

        series.bars.truncate(59);
        let error = bt.walk_forward(&series, strategy, &config).unwrap_err();
        assert!(error.to_string().contains("Insufficient data"));
        Ok(())
    }

    #[test]
    fn execution_policy_is_optional_in_backtest_config() -> Result<()> {
        let mut json = serde_json::to_value(BacktestConfig::default())?;
        assert!(json.get("execution").is_none());

        let legacy: BacktestConfig = serde_json::from_value(json.clone())?;
        assert_eq!(legacy.execution, ExecutionPolicy::NextOpen);

        json["execution"] = serde_json::json!({"model": "next_open"});
        let explicit: BacktestConfig = serde_json::from_value(json.clone())?;
        assert_eq!(explicit.execution, ExecutionPolicy::NextOpen);

        json["execution"] = serde_json::json!({"model": "teleport"});
        assert!(serde_json::from_value::<BacktestConfig>(json).is_err());
        Ok(())
    }

    #[test]
    fn walk_forward_warms_momentum_from_train_bars() -> Result<()> {
        let mut prices = vec![100.0; 1440];
        prices[720] = 102.0;
        let series = make_series(prices);
        let strategy = Strategy::MomentumSMA {
            lookback: 3,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let result = bt.walk_forward(
            &series,
            |_, _| strategy.clone(),
            &WalkForwardConfig {
                train_months: 1,
                test_months: 1,
                step_months: 1,
            },
        )?;

        let [window] = result.out_of_sample_results.as_slice() else {
            panic!("expected one test window");
        };
        assert_eq!(window.executed_orders, Some(1));
        assert_eq!(window.initial_capital, 1000.0);
        assert_eq!(window.equity_curve.len(), 720);
        Ok(())
    }

    #[test]
    fn walk_forward_ignores_train_signals_and_starts_each_window_fresh() -> Result<()> {
        let mut prices = vec![100.0; 2160];
        prices[719] = 120.0;
        prices[1439] = 120.0;
        let series = make_series(prices);
        let strategy = Strategy::MomentumSMA {
            lookback: 3,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let result = bt.walk_forward(
            &series,
            |_, _| strategy.clone(),
            &WalkForwardConfig {
                train_months: 1,
                test_months: 1,
                step_months: 1,
            },
        )?;

        assert_eq!(result.out_of_sample_results.len(), 2);
        for window in result.out_of_sample_results {
            assert_eq!(window.executed_orders, Some(0));
            assert_eq!(window.initial_capital, 1000.0);
            assert_eq!(window.equity_curve.first(), Some(&1000.0));
            assert_eq!(window.equity_curve.len(), 720);
        }
        Ok(())
    }

    #[test]
    fn metrics_distinguish_undefined_ratios_and_realized_results() -> Result<()> {
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.03,
            ..Default::default()
        });
        let cash = Strategy::Custom {
            name: "Cash".into(),
            config: serde_json::Value::Null,
        };
        let dca = Strategy::DCA {
            interval_hours: 24,
            amount: 100.0,
        };
        let momentum = Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let run = |prices, strategy| {
            let mut orders = Vec::new();
            let result = bt.run_with_budget(
                &make_series(prices),
                strategy,
                &BuyBudget::default(),
                |order| {
                    orders.push(order);
                    Ok(())
                },
            )?;
            Ok::<_, anyhow::Error>((result, orders))
        };

        let (idle, idle_orders) = run(vec![100.0, 110.0, 120.0, 130.0], &cash)?;
        assert!(idle_orders.is_empty());
        assert_eq!(idle.initial_capital, 1000.0);
        assert_eq!(idle.equity_curve, vec![1000.0; 4]);
        assert_eq!(idle.final_value, 1000.0);
        assert_eq!(idle.total_return, 0.0);
        assert_eq!(idle.max_drawdown, 0.0);
        assert_eq!(idle.num_trades, 0);
        assert_eq!(idle.sharpe_ratio, None);
        assert_eq!(idle.sortino_ratio, None);
        assert_eq!(idle.calmar_ratio, None);

        let (open, buys) = run(vec![100.0, 110.0, 120.0, 130.0], &dca)?;
        assert_eq!(buys.len(), 1);
        assert_eq!(
            (buys[0].side, buys[0].price, buys[0].cash),
            ("buy", 110.0, 900.0)
        );
        assert_eq!(buys[0].quantity, 100.0 / 110.0);
        let expected_equity = 900.0 + 130.0 * (100.0 / 110.0);
        assert!((open.final_value - expected_equity).abs() < 1e-10);
        assert!((open.total_return - (expected_equity / 1000.0 - 1.0)).abs() < 1e-10);
        assert_eq!(open.max_drawdown, 0.0);
        assert_eq!(open.num_trades, 0);
        assert!(open.sharpe_ratio.unwrap().is_finite());
        assert_eq!(open.sortino_ratio, None);
        assert_eq!(open.calmar_ratio, None);

        // A rise above the SMA signals a buy at 100. The next close signals a
        // sale at the following open, which is 90 in the loss and 105 in the win.
        let (loss, loss_orders) = run(vec![100.0, 110.0, 100.0, 90.0], &momentum)?;
        assert_eq!(loss_orders.len(), 2);
        assert_eq!((loss_orders[1].side, loss_orders[1].cash), ("sell", 990.0));
        assert_eq!(loss.equity_curve, vec![1000.0, 1000.0, 1000.0, 990.0]);
        assert_eq!(loss.final_value, 990.0);
        assert!((loss.total_return + 0.01).abs() < 1e-10);
        assert_eq!(loss.max_drawdown, 0.01);
        assert_eq!(loss.trade_log[0].pnl, Some(-10.0));
        assert_eq!(loss.num_trades, 1);
        let expected_excess_return = -0.01 / 3.0 * 8760.0 - 0.03;
        let expected_risk_ratio = expected_excess_return / (0.01 * 2920_f64.sqrt());
        assert!((loss.sharpe_ratio.unwrap() - expected_risk_ratio).abs() < 1e-10);
        assert!((loss.sortino_ratio.unwrap() - expected_risk_ratio).abs() < 1e-10);
        assert!((loss.calmar_ratio.unwrap() - (0.99_f64.powf(2920.0) - 1.0) / 0.01).abs() < 1e-10);

        let (win, win_orders) = run(vec![100.0, 110.0, 100.0, 105.0], &momentum)?;
        assert_eq!(win_orders.len(), 2);
        assert_eq!((win_orders[1].side, win_orders[1].cash), ("sell", 1005.0));
        assert_eq!(win.equity_curve, vec![1000.0, 1000.0, 1000.0, 1005.0]);
        assert_eq!(win.final_value, 1005.0);
        assert!((win.total_return - 0.005).abs() < 1e-10);
        assert_eq!(win.max_drawdown, 0.0);
        assert_eq!(win.trade_log[0].pnl, Some(5.0));
        assert_eq!(win.num_trades, 1);
        assert!(win.sharpe_ratio.unwrap().is_finite());
        assert_eq!(win.sortino_ratio, None);
        assert_eq!(win.calmar_ratio, None);

        for (result, rate, factor) in [
            (&idle, None, None),
            (&open, None, None),
            (&loss, Some(0.0), Some(ProfitFactor::Finite(0.0))),
            (&win, Some(1.0), Some(ProfitFactor::Infinite)),
        ] {
            assert_eq!(result.win_rate, rate);
            assert_eq!(result.profit_factor, factor);
            let reloaded: BacktestResult = serde_json::from_value(serde_json::to_value(result)?)?;
            assert_eq!(reloaded.profit_factor, factor);
        }
        Ok(())
    }

    #[test]
    fn test_simple_backtest() {
        let prices: Vec<f64> = (0..100).map(|i| 100.0 + i as f64 * 0.1).collect();
        let series = make_series(prices);
        let strategy = Strategy::DCA {
            interval_hours: 10,
            amount: 50.0,
        };
        let bt = Backtester::new(BacktestConfig::default());
        let result = bt.run(&series, &strategy).unwrap();

        // DCA only buys (no sells), so num_trades = 0 (completed round-trips).
        // Verify equity growth instead.
        assert_eq!(result.num_trades, 0);
        assert!(result.final_value > result.initial_capital);
        assert!(result.total_return > 0.0);
    }

    #[test]
    fn test_momentum_backtest() {
        // Extend series to ensure complete round-trip with causal execution:
        // - Signal at bar i uses bar i close, executes at bar i+1 open
        // - Need enough bars for: buy signal -> buy execution -> sell signal -> sell execution
        let prices = vec![
            100.0, 101.0, 102.0, 110.0, 115.0, 120.0, 125.0, 130.0, // uptrend
            125.0, 120.0, 115.0, 110.0, 105.0, 100.0, 95.0, 90.0, // downtrend triggers sell
            90.0, 90.0, 90.0, 90.0, // flat tail for execution
        ];
        let series = make_series(prices);
        let strategy = Strategy::MomentumSMA {
            lookback: 3,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig::default());
        let result = bt.run(&series, &strategy).unwrap();

        // Should have entered and exited (one completed round-trip = 1 trade)
        assert_eq!(result.num_trades, 1);
    }

    // CF-015: First-bar costs omitted from performance.
    // Initial capital must be the configured starting capital, not the first
    // post-trade equity. Regression test: flat $100 bars, DCA buys $100 once
    // with 10% fee on $1000 capital. Expected: initial=1000, final=990, return=-1%.
    #[test]
    fn test_cf015_first_bar_costs_included() {
        // 1500 flat bars at $100
        let prices = vec![100.0; 1500];
        let series = make_series(prices);
        // DCA interval 9999 > 1500 bars => only first bar buys
        let strategy = Strategy::DCA {
            interval_hours: 9999,
            amount: 100.0,
        };
        let config = BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.1,
            slippage: 0.0,
            risk_free_rate: 0.03,
            ..Default::default()
        };
        let bt = Backtester::new(config);
        let result = bt.run(&series, &strategy).unwrap();

        // Configured initial capital retained
        assert_eq!(result.initial_capital, 1000.0);
        // First-bar fee: $100 buy at 10% fee => $110 cost => final equity $990
        assert!(
            (result.final_value - 990.0).abs() < 1e-9,
            "final_value={}",
            result.final_value
        );
        // Return = -1% (990 - 1000) / 1000
        assert!(
            (result.total_return - (-0.01)).abs() < 1e-9,
            "total_return={}",
            result.total_return
        );
    }

    #[test]
    fn fills_at_next_open_and_reconciles_net_pnl() {
        let mut series = make_series(vec![100.0, 120.0, 125.0, 80.0, 90.0]);
        series.bars[2].open = 100.0;
        series.bars[2].low = 100.0;
        series.bars[4].open = 110.0;
        series.bars[4].high = 110.0;
        let strategy = Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.01,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let result = bt.run(&series, &strategy).unwrap();
        assert_eq!(result.trade_log.len(), 1);
        let trade = &result.trade_log[0];
        assert_eq!(trade.entry_time, series.bars[2].timestamp);
        assert_eq!(trade.exit_time, Some(series.bars[4].timestamp));
        assert_eq!(trade.quantity, 1.0);
        assert_eq!(trade.entry_price, 101.0);
        assert!((trade.exit_price.unwrap() - 108.9).abs() < 1e-9);
        assert!((trade.pnl.unwrap() - 7.9).abs() < 1e-9);
        assert!((result.final_value - 1007.9).abs() < 1e-9);
        assert_eq!(&result.equity_curve[..4], &[1000.0, 1000.0, 1024.0, 979.0]);

        // Truncating before the sell fill leaves the position marked at the last close.
        series.bars.pop();
        let prefix = bt.run(&series, &strategy).unwrap();
        assert_eq!(prefix.equity_curve, result.equity_curve[..4]);
        assert!(prefix.trade_log.is_empty());

        let poor = Backtester::new(BacktestConfig {
            initial_capital: 100.0,
            ..bt.config
        });
        let rejected = poor.run(&series, &strategy).unwrap();
        assert_eq!(rejected.equity_curve, vec![100.0; 4]);
        assert!(rejected.trade_log.is_empty());
    }

    #[test]
    fn minimum_allows_exact_buy_and_preserves_position_on_small_exit() {
        let series = make_series(vec![100.0, 120.0, 100.0, 80.0, 70.0]);
        let strategy = Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            slippage: 0.0,
            trading_fee: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let budget = BuyBudget {
            min_notional: Some(100.0),
            ..BuyBudget::default()
        };
        let mut events = Vec::new();
        let result = bt
            .run_with_budget(&series, &strategy, &budget, |e| {
                events.push((e.side, e.status, e.cash));
                Ok(())
            })
            .unwrap();
        assert_eq!(events[0], ("buy", "filled", 900.0));
        assert_eq!(events[1], ("sell", "below_min_notional", 900.0));
        assert!(result.trade_log.is_empty());
        assert_eq!(result.final_value, 970.0);
    }

    #[test]
    fn dip_reserve_carries_over_and_fills_at_the_next_open() {
        let mut prices = vec![100.0; 51];
        prices[23..].fill(90.0);
        prices[47] = 120.0;
        let series = make_series(prices);
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 100.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let strategy = Strategy::DipDCA {
            daily_allocation: 10.0,
            lookback_hours: 24,
            drop_fraction: 0.1,
        };
        let budget = BuyBudget {
            min_notional: Some(25.0),
            ..BuyBudget::default()
        };
        let mut fills = Vec::new();
        let result = bt
            .run_with_budget(&series, &strategy, &budget, |event| {
                if event.status == "filled" {
                    fills.push((event.signal_time, event.execution_time, event.cash));
                }
                Ok(())
            })
            .unwrap();
        assert_eq!(
            fills,
            vec![(series.bars[48].timestamp, series.bars[49].timestamp, 70.0)]
        );
        assert!(result.below_minimum_buys > 0);
        assert_eq!(result.dip_reserve, Some(0.0));
        assert_eq!(result.final_value, 100.0);
    }

    #[test]
    fn refuses_irregular_bars_and_accepts_one_bar() {
        let mut series = make_series(vec![100.0; 3]);
        let bt = Backtester::default();
        let strategy = Strategy::DCA {
            interval_hours: 1,
            amount: 100.0,
        };
        series.bars.remove(1);
        assert!(bt.run(&series, &strategy).is_err());
        series.bars.pop();
        let result = bt.run(&series, &strategy).unwrap();
        assert_eq!(result.final_value, bt.config.initial_capital);
        assert_eq!(result.total_return, 0.0);
    }

    #[test]
    fn single_position_buys_while_holding_are_not_journaled() {
        let series = make_series(vec![100.0, 100.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0]);
        let strategy = Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::new(BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        });
        let mut events = Vec::new();
        let result = bt
            .run_with_budget(&series, &strategy, &BuyBudget::default(), |e| {
                events.push((e.side, e.status));
                Ok(())
            })
            .unwrap();
        assert_eq!(events, vec![("buy", "filled")]);
        assert_eq!(result.skipped_buys, 0);
    }

    #[test]
    fn sell_while_flat_is_not_journaled() {
        let series = make_series(vec![100.0, 100.0, 100.0, 90.0, 80.0, 70.0]);
        let strategy = Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let bt = Backtester::default();
        let mut events = Vec::new();
        let result = bt
            .run_with_budget(&series, &strategy, &BuyBudget::default(), |e| {
                events.push((e.side, e.status));
                Ok(())
            })
            .unwrap();
        assert!(events.is_empty());
        assert_eq!(result.skipped_buys, 0);
    }

    #[test]
    fn vol_adjusted_dca_rejects_invalid_settings_before_simulation() {
        let series = make_series(vec![100.0; 30]);
        let bt = Backtester::default();
        let invalid = [
            (0.0, 24, 2.0, 10.0),
            (f64::NAN, 24, 2.0, 10.0),
            (-1.0, 24, 2.0, 10.0),
            (1.0, 0, 2.0, 10.0),
            (1.0, 24, -0.5, 10.0),
            (1.0, 24, f64::INFINITY, 10.0),
            (1.0, 24, 2.0, -1.0),
            (1.0, 24, 2.0, f64::NAN),
            (1.0, 24, 2.0, f64::INFINITY),
        ];
        for (base_amount, vol_lookback, vol_multiplier_max, vol_scale) in invalid {
            let strategy = Strategy::VolAdjustedDCA {
                base_amount,
                vol_lookback,
                vol_multiplier_max,
                vol_scale,
            };
            assert!(bt.run(&series, &strategy).is_err(), "{strategy:?}");
        }
    }
}
