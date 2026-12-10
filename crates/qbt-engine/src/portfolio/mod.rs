//! Multi-asset simulation on one shared cash account.
//!
//! # Daily buy budget scope
//!
//! Every leg spends from one shared cash balance, but `budget.daily_limit` is enforced
//! **per leg**: each leg owns its execution model, which tracks its own spending per UTC
//! date. Two legs may each spend up to the limit on the same day, so with a limit of 100
//! and enough cash, two legs can each buy 80 (160 in total). Shared cash is the only
//! account-wide constraint on buys. This is the legacy behaviour and the only scope
//! supported; see [`PortfolioSpec::DAILY_BUY_LIMIT_SCOPE`].

use crate::backtest::execution::{ExecutionModel, OpenContext};
use crate::backtest::{
    BacktestConfig, BacktestResult, BuyBudget, OrderEvent, Portfolio, StrategyRun, Trade,
    calculate_metrics,
};
use crate::data::PriceSeries;
use crate::run::validate_strategy;
use crate::strategy::{
    BarContext, PortfolioView, PositionPolicy, Signal, Strategy, StrategyRuntime,
};
use anyhow::{Result, ensure};
use chrono::{DateTime, TimeDelta, Utc};
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MissingBars {
    #[default]
    Error,
    Skip,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Leg {
    pub symbol: String,
    pub strategy: Strategy,
    #[serde(default)]
    pub quote_currency: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PortfolioSpec {
    pub version: u32,
    pub legs: Vec<Leg>,
    pub config: BacktestConfig,
    /// Buy budget applied to each leg separately. `daily_limit` caps one leg's buys per UTC
    /// date ([`Self::DAILY_BUY_LIMIT_SCOPE`]); it is not an account-wide cap, and legs
    /// together may spend up to `daily_limit` times the number of legs if cash allows.
    #[serde(default)]
    pub budget: BuyBudget,
    #[serde(default)]
    pub missing_bars: MissingBars,
}

#[derive(Debug, Clone, Serialize)]
pub struct LegSummary {
    pub symbol: String,
    pub final_quantity: f64,
    pub final_value: f64,
    pub executed_orders: usize,
    pub skipped_buys: usize,
}

#[derive(Debug, Clone, Serialize)]
pub struct PortfolioResult {
    /// For spec v2, read CAGR from `calendar_metrics`: this legacy-shaped result
    /// uses zero as a placeholder when calendar CAGR is unavailable.
    pub result: BacktestResult,
    pub timestamps: Vec<DateTime<Utc>>,
    pub legs: Vec<LegSummary>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub calendar_metrics: Option<PortfolioCalendarMetrics>,
}

/// V2 annualization evidence; event prices and execution are not resampled.
#[derive(Debug, Clone, Serialize)]
pub struct PortfolioCalendarMetrics {
    pub elapsed_seconds: f64,
    pub interval_seconds: i64,
    pub annualization_days: u16,
    pub complete_regular_grid: bool,
    pub cagr: Option<f64>,
    pub cagr_unavailable_reason: Option<CagrUnavailableReason>,
}

#[derive(Debug, Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CagrUnavailableReason {
    ZeroElapsedTime,
    NonFinite,
}

impl PortfolioSpec {
    pub const VERSION: u32 = 1;
    pub const CALENDAR_METRICS_VERSION: u32 = 2;

    pub fn validate_version(&self) -> Result<()> {
        ensure!(
            matches!(self.version, Self::VERSION | Self::CALENDAR_METRICS_VERSION),
            "Unsupported PortfolioSpec version {} (this QBT reads versions 1 and 2)",
            self.version
        );
        Ok(())
    }

    pub const MAX_LEGS: usize = 20;
    /// Scope of `budget.daily_limit` in a portfolio: each leg has its own daily allowance,
    /// reset on each new UTC date, while all legs draw on one shared cash balance.
    pub const DAILY_BUY_LIMIT_SCOPE: &'static str = "per_leg";

    pub fn validate(&self, series: &[PriceSeries]) -> Result<()> {
        self.validate_version()?;
        ensure!(
            (1..=Self::MAX_LEGS).contains(&self.legs.len()),
            "Portfolio needs 1 to {} legs",
            Self::MAX_LEGS
        );
        ensure!(
            series.len() == self.legs.len(),
            "Expected {} price series, found {}",
            self.legs.len(),
            series.len()
        );
        let timeframe = self.config.timeframe;
        let mut symbols = HashSet::new();
        for (leg, price_series) in self.legs.iter().zip(series) {
            ensure!(
                symbols.insert(leg.symbol.as_str()),
                "Duplicate leg symbol {}",
                leg.symbol
            );
            ensure!(
                price_series.symbol == leg.symbol,
                "Leg {} received series {}",
                leg.symbol,
                price_series.symbol
            );
            validate_strategy(&leg.strategy, timeframe)?;
            leg.strategy.validate_runtime_for(timeframe)?;
        }
        let mut currencies = self
            .legs
            .iter()
            .filter_map(|leg| leg.quote_currency.as_deref());
        if let Some(first) = currencies.next() {
            ensure!(
                currencies.all(|currency| currency == first),
                "Leg quote currencies must match"
            );
        }
        self.budget.validate()?;
        self.config.validate_account()?;
        ensure!(
            self.config.cash_flows.is_empty(),
            "Cash flows are not supported for portfolio runs"
        );
        ensure!(
            self.config.twr_method.is_legacy(),
            "Cash-flow return methods are not supported for portfolio runs"
        );
        match self.missing_bars {
            MissingBars::Error => {
                for price_series in series {
                    price_series.validate_gaps_allowed(timeframe)?;
                }
                let clock = event_clock(series);
                for price_series in series {
                    for &time in &clock {
                        ensure!(
                            price_series
                                .bars
                                .binary_search_by_key(&time, |bar| bar.timestamp)
                                .is_ok(),
                            "Leg {} has no bar at {time}",
                            price_series.symbol
                        );
                    }
                }
                for price_series in series {
                    price_series.validate_with(timeframe)?;
                }
            }
            MissingBars::Skip => {
                for price_series in series {
                    price_series.validate_gaps_allowed(timeframe)?;
                }
            }
        }
        Ok(())
    }
}

pub fn run_portfolio(
    spec: &PortfolioSpec,
    series: &[PriceSeries],
    mut record: impl FnMut(&str, &str, OrderEvent) -> Result<()>,
) -> Result<PortfolioResult> {
    spec.validate(series)?;
    let config = &spec.config;
    let timeframe = config.timeframe;
    let mut states = spec
        .legs
        .iter()
        .zip(series)
        .map(|(leg, price_series)| LegState::new(&leg.strategy, price_series, config))
        .collect::<Result<Vec<_>>>()?;
    let clock = event_clock(series);
    let mut cash = config.initial_capital;
    let mut equity = Vec::with_capacity(clock.len());
    let mut timestamps = Vec::with_capacity(clock.len());
    let mut weight_sum = 0.0;

    for (step, &time) in clock.iter().enumerate() {
        let present: Vec<bool> = states.iter().map(|state| state.has_bar_at(time)).collect();

        // Every leg's leading sells run first so their proceeds fund buys at the same open.
        // Volume-capped v1 keeps the legacy buy-before-sell order for an opposing carried buy.
        for finish in [false, true] {
            for (state, &here) in states.iter_mut().zip(&present) {
                if here {
                    state.open(finish, &mut cash, &spec.budget, &mut record)?;
                }
            }
        }

        for (state, &here) in states.iter_mut().zip(&present) {
            if here {
                state.last_close = Some(state.series.bars[state.cursor].close);
            }
        }
        if step == 0 {
            equity.push(cash);
        } else {
            let positions = states
                .iter()
                .filter_map(|state| {
                    state
                        .last_close
                        .map(|close| state.portfolio.position_quantity * close)
                })
                .fold(0.0, |sum, value| sum + value);
            let value = cash + positions;
            weight_sum += positions / value;
            equity.push(value);
        }
        timestamps.push(time);

        for (state, &here) in states.iter_mut().zip(&present) {
            if !here {
                continue;
            }
            let series = state.series;
            let context = BarContext {
                bars: &series.bars[..=state.cursor],
                index: state.cursor,
                portfolio: PortfolioView {
                    cash,
                    position_quantity: state.portfolio.position_quantity,
                },
            };
            state.pending = Some(state.runtime.on_bar(&context));
            state.cursor += 1;
        }
    }

    let legs = states
        .iter()
        .map(|state| LegSummary {
            symbol: state.series.symbol.clone(),
            final_quantity: state.portfolio.position_quantity,
            final_value: state
                .last_close
                .map_or(0.0, |close| state.portfolio.position_quantity * close),
            executed_orders: state.executed_orders,
            skipped_buys: state.skipped_buys,
        })
        .collect();
    let max_waiting = states.iter().map(|s| s.max_waiting).max().unwrap_or(0);
    let trades: Vec<Trade> = states
        .iter_mut()
        .flat_map(|state| std::mem::take(&mut state.trades))
        .collect();

    let mut metrics = calculate_metrics(
        &equity,
        &trades,
        config.risk_free_rate,
        timeframe.bars_per_year(),
        None,
    );
    let calendar_metrics = (spec.version == PortfolioSpec::CALENDAR_METRICS_VERSION).then(|| {
        let elapsed_seconds = (clock[clock.len() - 1] - clock[0]).as_seconds_f64();
        // Equality of lengths suffices: every leg's strictly increasing timestamps are
        // a subset of the union. Check the union cadence separately.
        let interval_seconds = timeframe.seconds();
        let annualization_days = 365;
        let complete_regular_grid = clock.len() >= 2
            && series.iter().all(|leg| leg.bars.len() == clock.len())
            && clock
                .windows(2)
                .all(|pair| pair[1] - pair[0] == TimeDelta::seconds(interval_seconds));
        let cagr = (elapsed_seconds > 0.0)
            .then(|| {
                let seconds_per_year = f64::from(annualization_days) * 86_400.0;
                (metrics.final_value / metrics.initial_capital)
                    .powf(seconds_per_year / elapsed_seconds)
                    - 1.0
            })
            .filter(|value| value.is_finite());
        // BacktestResult has a non-optional CAGR shared with legacy simulations. V2
        // reports use the optional calendar value, not this zero fallback.
        metrics.cagr = cagr.unwrap_or_default();
        metrics.calmar_ratio =
            cagr.and_then(|cagr| crate::metrics::finite_ratio(cagr, metrics.max_drawdown));
        if !complete_regular_grid {
            metrics.sharpe_ratio = None;
            metrics.sortino_ratio = None;
        }
        PortfolioCalendarMetrics {
            elapsed_seconds,
            interval_seconds,
            annualization_days,
            complete_regular_grid,
            cagr,
            cagr_unavailable_reason: cagr.is_none().then_some(if elapsed_seconds == 0.0 {
                CagrUnavailableReason::ZeroElapsedTime
            } else {
                CagrUnavailableReason::NonFinite
            }),
        }
    });
    metrics.dip_reserve = states.iter().any(|s| s.has_allocation).then(|| {
        states
            .iter()
            .filter(|s| s.has_allocation)
            .map(|s| s.model.reserve())
            .sum()
    });
    metrics.max_reserve_wait_hours = max_waiting * timeframe.seconds() as usize / 3_600;
    metrics.mean_asset_weight = Some(weight_sum / equity.len() as f64);
    metrics.skipped_buys = states.iter().map(|s| s.skipped_buys).sum();
    metrics.below_minimum_buys = states.iter().map(|s| s.below_minimum_buys).sum();
    metrics.executed_orders = Some(states.iter().map(|s| s.executed_orders).sum());
    metrics.strategy_name = "Portfolio".into();

    Ok(PortfolioResult {
        result: metrics,
        timestamps,
        legs,
        calendar_metrics,
    })
}

fn event_clock(series: &[PriceSeries]) -> Vec<DateTime<Utc>> {
    let mut clock: Vec<_> = series
        .iter()
        .flat_map(|s| s.bars.iter().map(|bar| bar.timestamp))
        .collect();
    clock.sort_unstable();
    clock.dedup();
    clock
}

/// One leg's simulation state. Its `model` keeps the leg's own daily buy spending, so
/// `budget.daily_limit` applies per leg; only `cash` is shared between legs.
struct LegState<'a> {
    strategy: &'a Strategy,
    series: &'a PriceSeries,
    runtime: Box<dyn StrategyRuntime>,
    position_policy: PositionPolicy,
    has_allocation: bool,
    model: Box<dyn ExecutionModel>,
    portfolio: Portfolio,
    trades: Vec<Trade>,
    cursor: usize,
    pending: Option<Signal>,
    last_close: Option<f64>,
    executed_orders: usize,
    skipped_buys: usize,
    below_minimum_buys: usize,
    waiting: usize,
    max_waiting: usize,
}

impl<'a> LegState<'a> {
    fn new(
        strategy: &'a Strategy,
        series: &'a PriceSeries,
        config: &BacktestConfig,
    ) -> Result<Self> {
        let StrategyRun {
            runtime,
            position_policy,
            allocation,
            ..
        } = StrategyRun::for_strategy(strategy, config.timeframe)?;
        let first_day = series.bars[0].timestamp.date_naive();
        Ok(Self {
            strategy,
            series,
            runtime,
            position_policy,
            has_allocation: allocation.is_some(),
            // A model per leg: its daily spent counter is this leg's alone.
            model: config.execution.build(
                config.trading_fee,
                config.slippage,
                allocation,
                config.initial_capital,
                first_day,
            ),
            portfolio: Portfolio::new(config.initial_capital),
            trades: Vec::new(),
            cursor: 0,
            pending: None,
            last_close: None,
            executed_orders: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            waiting: 0,
            max_waiting: 0,
        })
    }

    fn has_bar_at(&self, time: DateTime<Utc>) -> bool {
        self.series
            .bars
            .get(self.cursor)
            .is_some_and(|bar| bar.timestamp == time)
    }

    /// Run one phase of this leg's open: its leading sells, or the rest when `finish` is set.
    ///
    /// `budget` is the portfolio-wide spec, but the daily limit it carries is checked
    /// against this leg's own spending; `cash` is the shared account balance.
    fn open(
        &mut self,
        finish: bool,
        cash: &mut f64,
        budget: &BuyBudget,
        record: &mut dyn FnMut(&str, &str, OrderEvent) -> Result<()>,
    ) -> Result<()> {
        let Some(signal) = self.pending else {
            return Ok(());
        };
        let series = self.series;
        let strategy = self.strategy;
        let ctx = OpenContext {
            signal_bar: &series.bars[self.cursor - 1],
            exec_bar: &series.bars[self.cursor],
            budget,
            minimum: budget.min_notional.unwrap_or(0.0),
            cash_before_flow: *cash,
            cap_reserve_by_cash: false,
            position_policy: self.position_policy,
        };
        let symbol = series.symbol.as_str();
        let name = strategy.name();
        let mut executed = 0;
        self.portfolio.cash = *cash;
        let mut sink = |event: OrderEvent| {
            executed += usize::from(matches!(event.status, "filled" | "partial"));
            record(symbol, name, event)
        };
        if !finish {
            self.model.open_sells(
                signal,
                &ctx,
                &mut self.portfolio,
                &mut self.trades,
                &mut sink,
            )?;
            *cash = self.portfolio.cash;
            self.executed_orders += executed;
            return Ok(());
        }
        self.pending = None;
        let outcome = self.model.finish_open(
            signal,
            &ctx,
            &mut self.portfolio,
            &mut self.trades,
            &mut sink,
        )?;
        *cash = self.portfolio.cash;
        self.executed_orders += executed;
        self.skipped_buys += outcome.skipped_buys;
        self.below_minimum_buys += outcome.below_minimum_buys;
        if self.model.reserve() > 0.0 && !outcome.dip_filled {
            self.waiting += 1;
            self.max_waiting = self.max_waiting.max(self.waiting);
        } else {
            self.waiting = 0;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backtest::{Backtester, ExecutionPolicy, MinNotionalScope, Remainder};
    use crate::data::Bar;
    use crate::strategy::{BarRule, Regime};
    use chrono::TimeZone;

    type Ledger = Vec<(String, String, OrderEvent)>;

    fn hour(index: i64) -> DateTime<Utc> {
        Utc.timestamp_opt(index * 3_600, 0).unwrap()
    }

    /// Bars as (hour, open, close) rows.
    fn series(symbol: &str, rows: &[(i64, f64, f64)]) -> PriceSeries {
        PriceSeries {
            symbol: symbol.into(),
            bars: rows
                .iter()
                .map(|&(index, open, close)| Bar {
                    timestamp: hour(index),
                    open,
                    high: open.max(close),
                    low: open.min(close),
                    close,
                    volume: 1_000.0,
                })
                .collect(),
        }
    }

    fn bar_rule(name: &str, condition: &str, amount: f64) -> Strategy {
        Strategy::BarRuleV1(
            serde_json::from_value::<BarRule>(serde_json::json!({
                "name": name,
                "revision": 1,
                "buy_when": condition,
                "amount": amount,
            }))
            .unwrap(),
        )
    }

    fn spec(
        legs: Vec<(&str, Strategy)>,
        capital: f64,
        fee: f64,
        missing_bars: MissingBars,
    ) -> PortfolioSpec {
        PortfolioSpec {
            version: PortfolioSpec::VERSION,
            legs: legs
                .into_iter()
                .map(|(symbol, strategy)| Leg {
                    symbol: symbol.into(),
                    strategy,
                    quote_currency: None,
                })
                .collect(),
            config: BacktestConfig {
                initial_capital: capital,
                trading_fee: fee,
                slippage: 0.0,
                risk_free_rate: 0.0,
                ..Default::default()
            },
            budget: BuyBudget::default(),
            missing_bars,
        }
    }

    fn run(spec: &PortfolioSpec, series: &[PriceSeries]) -> Result<(PortfolioResult, Ledger)> {
        let mut ledger = Vec::new();
        let result = run_portfolio(spec, series, |symbol, name, event| {
            ledger.push((symbol.to_owned(), name.to_owned(), event));
            Ok(())
        })?;
        Ok((result, ledger))
    }

    fn near(actual: f64, expected: f64) {
        assert!((actual - expected).abs() <= 1e-9, "{actual} != {expected}");
    }

    /// Rebuild equity from the ledger and check it at every clock step.
    fn reconcile(series: &[PriceSeries], out: &PortfolioResult, ledger: &Ledger) {
        let mut cash = out.result.initial_capital;
        let mut quantity = vec![0.0; series.len()];
        let mut last_close: Vec<Option<f64>> = vec![None; series.len()];
        let mut events = ledger.iter().peekable();
        for (&time, &equity) in out.timestamps.iter().zip(&out.result.equity_curve) {
            while let Some((symbol, _, event)) =
                events.next_if(|(_, _, event)| event.execution_time == time)
            {
                let leg = series.iter().position(|s| &s.symbol == symbol).unwrap();
                let signed = if event.side == "buy" {
                    event.quantity
                } else {
                    -event.quantity
                };
                quantity[leg] += signed;
                cash = event.cash;
            }
            for (leg, price_series) in series.iter().enumerate() {
                if let Ok(index) = price_series
                    .bars
                    .binary_search_by_key(&time, |bar| bar.timestamp)
                {
                    last_close[leg] = Some(price_series.bars[index].close);
                }
            }
            let positions: f64 = (0..series.len())
                .filter_map(|leg| last_close[leg].map(|close| quantity[leg] * close))
                .sum();
            near(equity, cash + positions);
        }
        assert!(events.next().is_none());
        for (leg, summary) in out.legs.iter().enumerate() {
            near(summary.final_quantity, quantity[leg]);
        }
    }

    fn synthetic(symbol: &str, count: usize) -> PriceSeries {
        let closes: Vec<f64> = (0..count)
            .map(|i| {
                let x = i as f64;
                100.0 + 10.0 * (x * 0.21).sin() + 4.0 * (x * 0.053).cos() + 0.05 * x
            })
            .collect();
        let rows: Vec<(i64, f64, f64)> = closes
            .iter()
            .enumerate()
            .map(|(i, &close)| {
                let open = if i == 0 { close } else { closes[i - 1] };
                (i as i64, open, close)
            })
            .collect();
        series(symbol, &rows)
    }

    fn same_event(a: &OrderEvent, b: &OrderEvent) -> bool {
        a.signal_time == b.signal_time
            && a.execution_time == b.execution_time
            && a.side == b.side
            && a.status == b.status
            && a.price.to_bits() == b.price.to_bits()
            && a.quantity.to_bits() == b.quantity.to_bits()
            && a.fee.to_bits() == b.fee.to_bits()
            && a.cash.to_bits() == b.cash.to_bits()
    }

    #[test]
    fn portfolio_rejects_external_cash_flows() {
        let series = synthetic("TEST", 2);
        let mut spec = spec(
            vec![(
                "TEST",
                Strategy::DCA {
                    interval_hours: 24,
                    amount: 100.0,
                },
            )],
            1_000.0,
            0.0,
            MissingBars::Error,
        );
        spec.config.cash_flows.push(crate::backtest::CashFlow {
            timestamp: series.bars[1].timestamp,
            amount: 100.0,
        });
        let error = spec.validate(std::slice::from_ref(&series)).unwrap_err();
        assert_eq!(
            error.to_string(),
            "Cash flows are not supported for portfolio runs"
        );
        spec.config.cash_flows.clear();
        spec.config.twr_method = crate::backtest::TwrMethod::OpenLinkedV2;
        assert_eq!(
            spec.validate(&[series]).unwrap_err().to_string(),
            "Cash-flow return methods are not supported for portfolio runs"
        );
    }

    #[test]
    fn one_leg_matches_single_run() -> Result<()> {
        assert_one_leg_parity(ExecutionPolicy::NextOpen)?;
        assert_one_leg_parity(ExecutionPolicy::VolumeCapped {
            version: 2,
            participation: 0.0005,
            remainder: Remainder::Carry { max_bars: 2 },
            min_notional_scope: MinNotionalScope::Order,
        })
    }

    fn assert_one_leg_parity(execution: ExecutionPolicy) -> Result<()> {
        let price_series = synthetic("TEST", 200);
        let config = BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.001,
            slippage: 0.0005,
            risk_free_rate: 0.03,
            execution,
            ..Default::default()
        };
        let budget = BuyBudget {
            daily_limit: Some(150.0),
            min_notional: Some(5.0),
            ..Default::default()
        };
        let strategies = [
            Strategy::DCA {
                interval_hours: 24,
                amount: 100.0,
            },
            Strategy::DipDCA {
                daily_allocation: 200.0,
                lookback_hours: 24,
                drop_fraction: 0.02,
            },
            Strategy::MomentumSMA {
                lookback: 5,
                buy_threshold: 0.01,
                sell_threshold: 0.01,
            },
            Strategy::VolAdjustedDCA {
                base_amount: 50.0,
                vol_lookback: 10,
                vol_multiplier_max: 2.0,
                vol_scale: 10.0,
            },
            Strategy::RegimeSwitch {
                fast_sma: 5,
                slow_sma: 20,
                buy_regime: Regime::Bull,
                sell_regime: Regime::Bear,
            },
        ];
        for strategy in strategies {
            let mut single_ledger = Vec::new();
            let single = Backtester::new(config.clone()).run_with_budget(
                &price_series,
                &strategy,
                &budget,
                |event| {
                    single_ledger.push(event);
                    Ok(())
                },
            )?;
            let portfolio_spec = PortfolioSpec {
                version: PortfolioSpec::VERSION,
                legs: vec![Leg {
                    symbol: "TEST".into(),
                    strategy: strategy.clone(),
                    quote_currency: None,
                }],
                config: config.clone(),
                budget: budget.clone(),
                missing_bars: MissingBars::Error,
            };
            let series = std::slice::from_ref(&price_series);
            let (portfolio, ledger) = run(&portfolio_spec, series)?;

            assert_eq!(
                portfolio.result.equity_curve.len(),
                single.equity_curve.len()
            );
            for (a, b) in portfolio
                .result
                .equity_curve
                .iter()
                .zip(&single.equity_curve)
            {
                assert_eq!(a.to_bits(), b.to_bits(), "{}", strategy.name());
            }
            assert_eq!(ledger.len(), single_ledger.len(), "{}", strategy.name());
            for ((_, _, a), b) in ledger.iter().zip(&single_ledger) {
                assert!(same_event(a, b), "{}", strategy.name());
            }
            reconcile(series, &portfolio, &ledger);

            let mut single_json = serde_json::to_value(&single)?;
            let mut portfolio_json = serde_json::to_value(&portfolio.result)?;
            single_json.as_object_mut().unwrap().remove("strategy_name");
            portfolio_json
                .as_object_mut()
                .unwrap()
                .remove("strategy_name");
            assert_eq!(portfolio_json, single_json, "{}", strategy.name());
        }
        Ok(())
    }

    #[test]
    fn shared_cash_blocks_the_second_buy() -> Result<()> {
        let rows = [(0, 100.0, 110.0), (1, 100.0, 100.0), (2, 100.0, 100.0)];
        let series_list = [series("A", &rows), series("B", &rows)];
        let portfolio_spec = spec(
            vec![
                ("A", bar_rule("AlphaRule", "close_above_open", 600.0)),
                ("B", bar_rule("BetaRule", "close_above_open", 600.0)),
            ],
            1000.0,
            0.0,
            MissingBars::Error,
        );
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let events: Vec<_> = ledger
            .iter()
            .map(|(symbol, _, e)| (symbol.as_str(), e.side, e.status, e.cash))
            .collect();
        assert_eq!(
            events,
            [
                ("A", "buy", "filled", 400.0),
                ("B", "buy", "insufficient_cash", 400.0),
            ]
        );
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn calendar_metrics_require_a_complete_common_grid_not_just_regular_union() -> Result<()> {
        let mut portfolio_spec = spec(
            vec![
                ("A", bar_rule("AlphaRule", "close_above_open", 80.0)),
                ("B", bar_rule("BetaRule", "close_above_open", 80.0)),
            ],
            1000.0,
            0.0,
            MissingBars::Skip,
        );
        portfolio_spec.version = PortfolioSpec::CALENDAR_METRICS_VERSION;
        let a = series(
            "A",
            &[(0, 100.0, 110.0), (1, 100.0, 110.0), (2, 100.0, 100.0)],
        );
        let mut b = series("B", &[(0, 100.0, 110.0), (2, 100.0, 100.0)]);
        let (out, _) = run(&portfolio_spec, &[a.clone(), b.clone()])?;
        assert_eq!(out.timestamps, [hour(0), hour(1), hour(2)]);
        assert!(!out.calendar_metrics.unwrap().complete_regular_grid);
        assert_eq!(out.result.sharpe_ratio, None);
        for bar in &mut b.bars {
            bar.timestamp += TimeDelta::minutes(30);
        }
        let (out, _) = run(&portfolio_spec, &[a, b])?;
        let calendar = out.calendar_metrics.unwrap();
        assert_eq!(calendar.elapsed_seconds, 9000.0);
        assert!(!calendar.complete_regular_grid);
        assert_eq!(out.result.sortino_ratio, None);
        Ok(())
    }

    #[test]
    fn daily_limit_is_per_leg_not_account_wide() -> Result<()> {
        // Two legs each buy 80 on the same UTC date under a daily limit of 100. Together they
        // spend 160, which an account-wide cap would block, but the limit is per leg.
        let rows = [(0, 100.0, 110.0), (1, 100.0, 110.0), (2, 100.0, 100.0)];
        let series_list = [series("A", &rows), series("B", &rows)];
        let mut portfolio_spec = spec(
            vec![
                ("A", bar_rule("AlphaRule", "close_above_open", 80.0)),
                ("B", bar_rule("BetaRule", "close_above_open", 80.0)),
            ],
            1000.0,
            0.0,
            MissingBars::Error,
        );
        portfolio_spec.budget.daily_limit = Some(100.0);
        assert_eq!(PortfolioSpec::DAILY_BUY_LIMIT_SCOPE, "per_leg");
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let rows: Vec<_> = ledger
            .iter()
            .map(|(symbol, _, e)| (e.execution_time, symbol.as_str(), e.side, e.status))
            .collect();
        assert_eq!(
            rows,
            [
                (hour(1), "A", "buy", "filled"),
                (hour(1), "B", "buy", "filled"),
                (hour(2), "A", "buy", "filled"),
                (hour(2), "B", "buy", "filled"),
            ]
        );
        // Both legs fill 80 at hour 1 (160 together), then each is cut to its own remaining
        // allowance of 20 at hour 2, still on the same UTC date: 100 per leg, 200 in total.
        let spent: Vec<_> = ledger
            .iter()
            .map(|(_, _, e)| e.price * e.quantity)
            .collect();
        for (actual, expected) in spent.iter().zip([80.0, 80.0, 20.0, 20.0]) {
            near(*actual, expected);
        }
        for (_, _, event) in &ledger {
            assert_eq!(event.execution_time.date_naive(), hour(0).date_naive());
        }
        near(ledger[1].2.cash, 840.0);
        near(ledger[3].2.cash, 800.0);
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn sells_run_before_buys_at_the_same_open() -> Result<()> {
        let buyer = series(
            "B",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 100.0),
                (3, 100.0, 105.0),
                (4, 100.0, 100.0),
            ],
        );
        let seller = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 110.0),
                (2, 100.0, 112.0),
                (3, 112.0, 90.0),
                (4, 100.0, 100.0),
            ],
        );
        // The buyer leg comes first, so only the sells-first rule lets it fill.
        let portfolio_spec = spec(
            vec![
                ("B", bar_rule("BuyRule", "close_above_open", 120.0)),
                (
                    "A",
                    Strategy::MomentumSMA {
                        lookback: 2,
                        buy_threshold: 0.01,
                        sell_threshold: 0.01,
                    },
                ),
            ],
            150.0,
            0.0,
            MissingBars::Error,
        );
        let series_list = [buyer, seller];
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let at_exit: Vec<_> = ledger
            .iter()
            .filter(|(_, _, e)| e.execution_time == hour(4))
            .map(|(symbol, _, e)| (symbol.as_str(), e.side, e.status, e.cash))
            .collect();
        assert_eq!(
            at_exit,
            [("A", "sell", "filled", 150.0), ("B", "buy", "filled", 30.0)]
        );
        near(out.result.equity_curve[4], 150.0);
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn carried_sells_run_before_buys_at_the_same_open() -> Result<()> {
        let buyer = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 100.0),
                (3, 100.0, 110.0),
                (4, 100.0, 100.0),
            ],
        );
        let mut seller = series(
            "B",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 110.0),
                (2, 100.0, 90.0),
                (3, 100.0, 90.0),
                (4, 100.0, 100.0),
            ],
        );
        // B's sell signal at hour 2 can only fill 5 of 9 units at hour 3; 4 carry to hour 4.
        seller.bars[2].volume = 10.0;
        let mut portfolio_spec = spec(
            vec![
                ("A", bar_rule("BuyRule", "close_above_open", 1000.0)),
                (
                    "B",
                    Strategy::MomentumSMA {
                        lookback: 2,
                        buy_threshold: 0.01,
                        sell_threshold: 0.01,
                    },
                ),
            ],
            1200.0,
            0.0,
            MissingBars::Error,
        );
        portfolio_spec.config.execution = ExecutionPolicy::VolumeCapped {
            version: 1,
            participation: 0.5,
            remainder: Remainder::Carry { max_bars: 5 },
            min_notional_scope: MinNotionalScope::Order,
        };
        portfolio_spec.budget.entry_amount = Some(900.0);
        let series_list = [buyer, seller];
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let rows: Vec<_> = ledger
            .iter()
            .map(|(symbol, _, e)| (e.execution_time, symbol.as_str(), e.side, e.status, e.cash))
            .collect();
        assert_eq!(
            rows,
            [
                (hour(2), "B", "buy", "filled", 300.0),
                (hour(3), "B", "sell", "partial", 800.0),
                (hour(4), "B", "sell", "filled", 1200.0),
                (hour(4), "A", "buy", "filled", 200.0),
            ]
        );
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn sell_after_a_carried_buy_stays_in_the_buy_pass() -> Result<()> {
        let buyer = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 110.0),
                (3, 100.0, 100.0),
            ],
        );
        let mut trader = series(
            "B",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 110.0),
                (2, 100.0, 90.0),
                (3, 100.0, 100.0),
            ],
        );
        // B's buy at hour 2 fills 5 of 9 units; the rest carries into hour 3, where B also sells.
        trader.bars[1].volume = 10.0;
        let mut portfolio_spec = spec(
            vec![
                ("A", bar_rule("BuyRule", "close_above_open", 600.0)),
                (
                    "B",
                    Strategy::MomentumSMA {
                        lookback: 2,
                        buy_threshold: 0.01,
                        sell_threshold: 0.01,
                    },
                ),
            ],
            1000.0,
            0.0,
            MissingBars::Error,
        );
        portfolio_spec.config.execution = ExecutionPolicy::VolumeCapped {
            version: 1,
            participation: 0.5,
            remainder: Remainder::Carry { max_bars: 5 },
            min_notional_scope: MinNotionalScope::Order,
        };
        portfolio_spec.budget.entry_amount = Some(900.0);
        let series_list = [buyer, trader];
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let rows: Vec<_> = ledger
            .iter()
            .map(|(symbol, _, e)| (e.execution_time, symbol.as_str(), e.side, e.status))
            .collect();
        // A's buy is decided before B's sale adds cash, as B's single run buys before it sells.
        assert_eq!(
            rows,
            [
                (hour(2), "B", "buy", "partial"),
                (hour(3), "A", "buy", "insufficient_cash"),
                (hour(3), "B", "buy", "filled"),
                (hour(3), "B", "sell", "filled"),
            ]
        );
        for ((_, _, event), cash) in ledger.iter().zip([500.0, 500.0, 100.0, 1000.0]) {
            near(event.cash, cash);
        }
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn v2_cancels_carried_buy_so_the_sale_funds_other_legs() -> Result<()> {
        let buyer = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 110.0),
                (3, 100.0, 100.0),
            ],
        );
        let mut trader = series(
            "B",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 110.0),
                (2, 100.0, 90.0),
                (3, 100.0, 100.0),
            ],
        );
        // B's buy at hour 2 fills 5 of 9 units; the rest carries into hour 3, where B also sells.
        trader.bars[1].volume = 10.0;
        let mut portfolio_spec = spec(
            vec![
                ("A", bar_rule("BuyRule", "close_above_open", 600.0)),
                (
                    "B",
                    Strategy::MomentumSMA {
                        lookback: 2,
                        buy_threshold: 0.01,
                        sell_threshold: 0.01,
                    },
                ),
            ],
            1000.0,
            0.0,
            MissingBars::Error,
        );
        portfolio_spec.config.execution = ExecutionPolicy::VolumeCapped {
            version: 2,
            participation: 0.5,
            remainder: Remainder::Carry { max_bars: 5 },
            min_notional_scope: MinNotionalScope::Order,
        };
        portfolio_spec.budget.entry_amount = Some(900.0);
        let series_list = [buyer, trader];
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        let rows: Vec<_> = ledger
            .iter()
            .map(|(symbol, _, e)| (e.execution_time, symbol.as_str(), e.side, e.status))
            .collect();
        assert_eq!(
            rows,
            [
                (hour(2), "B", "buy", "partial"),
                (hour(3), "B", "buy", "cancelled"),
                (hour(3), "B", "sell", "filled"),
                (hour(3), "A", "buy", "filled"),
            ]
        );
        for ((_, _, event), cash) in ledger.iter().zip([500.0, 500.0, 1000.0, 400.0]) {
            near(event.cash, cash);
        }
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn fees_are_deducted_from_cash_on_each_fill() -> Result<()> {
        let rows = [(0, 100.0, 110.0), (1, 100.0, 110.0), (2, 100.0, 110.0)];
        let series_list = [series("FEE", &rows)];
        let portfolio_spec = spec(
            vec![("FEE", bar_rule("FeeRule", "close_above_open", 100.0))],
            1000.0,
            0.001,
            MissingBars::Error,
        );
        let (out, ledger) = run(&portfolio_spec, &series_list)?;
        assert_eq!(ledger.len(), 2);
        for (_, _, event) in &ledger {
            assert_eq!(event.side, "buy");
            assert_eq!(event.status, "filled");
            near(event.quantity, 1.0);
            near(event.fee, 0.1);
        }
        near(ledger[0].2.cash, 899.9);
        near(ledger[1].2.cash, 799.8);
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }

    #[test]
    fn missing_bar_fails_with_leg_and_time() {
        let full = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 100.0),
                (3, 100.0, 100.0),
            ],
        );
        let gappy = series(
            "B",
            &[(0, 100.0, 100.0), (2, 100.0, 100.0), (3, 100.0, 100.0)],
        );
        let portfolio_spec = spec(
            vec![
                ("A", bar_rule("AlphaRule", "close_below_open", 100.0)),
                ("B", bar_rule("BetaRule", "close_below_open", 100.0)),
            ],
            1000.0,
            0.0,
            MissingBars::Error,
        );
        let error = run_portfolio(&portfolio_spec, &[full, gappy], |_, _, _| Ok(())).unwrap_err();
        assert!(
            error
                .to_string()
                .contains("Leg B has no bar at 1970-01-01 01:00:00 UTC"),
            "{error}"
        );
    }

    #[test]
    fn skipped_bars_carry_marks_and_fill_at_the_next_own_bar() -> Result<()> {
        let flat = series(
            "A",
            &[
                (0, 100.0, 100.0),
                (1, 100.0, 100.0),
                (2, 100.0, 100.0),
                (3, 100.0, 100.0),
                (4, 100.0, 100.0),
            ],
        );
        // B has no bar at hour 2.
        let gappy = series(
            "B",
            &[
                (0, 100.0, 105.0),
                (1, 100.0, 110.0),
                (3, 100.0, 100.0),
                (4, 100.0, 100.0),
            ],
        );
        let portfolio_spec = spec(
            vec![
                ("A", bar_rule("AlphaRule", "close_below_open", 100.0)),
                ("B", bar_rule("BetaRule", "close_above_open", 100.0)),
            ],
            1000.0,
            0.0,
            MissingBars::Skip,
        );
        let series_list = [flat, gappy];
        let (out, ledger) = run(&portfolio_spec, &series_list)?;

        assert_eq!(out.timestamps.len(), 5);
        assert_eq!(
            out.result.equity_curve,
            vec![1000.0, 1010.0, 1010.0, 1000.0, 1000.0]
        );
        let buys: Vec<_> = ledger
            .iter()
            .filter(|(symbol, _, _)| symbol == "B")
            .map(|(_, _, e)| (e.signal_time, e.execution_time))
            .collect();
        assert_eq!(buys, [(hour(0), hour(1)), (hour(1), hour(3))]);
        reconcile(&series_list, &out, &ledger);
        Ok(())
    }
}
