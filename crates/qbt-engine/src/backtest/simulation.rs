use super::execution::{ExecutionModel, OpenContext};
use super::{
    BacktestConfig, BacktestResult, BuyBudget, CashFlowMetrics, OrderEvent, Trade, TwrMethod,
};
use crate::data::{Bar, Timeframe};
use crate::metrics::{PerformanceMetrics, xirr};
use crate::strategy::{BarContext, PortfolioView, PositionPolicy, Strategy, StrategyRuntime};
use anyhow::{Result, ensure};
use chrono::{DateTime, Utc};

/// A runtime with the account policies it trades under.
pub(crate) struct StrategyRun<'a> {
    pub(super) name: &'a str,
    pub(super) strategy: Option<&'a Strategy>,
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
struct Lot {
    quantity: f64,
    cost_per_unit: f64, // includes entry fee
    entry_time: chrono::DateTime<chrono::Utc>,
}

/// A preview of representable lot changes, used before any fill or cash is booked.
pub(super) struct FifoSale {
    pub(super) quantity: f64,
    full_lots: usize,
    retained: Option<f64>,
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

    pub(super) fn has_lots(&self) -> bool {
        !self.lots.is_empty()
    }

    pub(super) fn buy(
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

    pub(super) fn sell(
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

    pub(super) fn plan_fifo_sale(&self, requested: f64) -> FifoSale {
        // A whole-position sale can exhaust all lots directly. Computing successive
        // remainders from the rounded position can otherwise strand the last lot.
        // The account and fill ledger use the rounded f64 position total; FIFO
        // trade rows still record each lot's full quantity, including smaller lots
        // whose quantities rounded away in that aggregate.
        if requested > 0.0 && requested >= self.position_quantity {
            return FifoSale {
                quantity: self.position_quantity,
                full_lots: self.lots.len(),
                retained: None,
            };
        }
        let mut plan = FifoSale {
            quantity: 0.0,
            full_lots: 0,
            retained: None,
        };
        for lot in &self.lots {
            let remaining = requested - plan.quantity;
            if remaining <= 0.0 {
                break;
            }
            if lot.quantity <= remaining {
                let total = plan.quantity + lot.quantity;
                if total > requested {
                    break;
                }
                plan.quantity = total;
                plan.full_lots += 1;
                continue;
            }

            // Work in this lot's asset units. If rounding lowered the retained
            // quantity too far, keep the next representable value instead. A
            // request below the lot's precision makes no sale rather than
            // crediting cash for an unchanged lot or skipping ahead in FIFO.
            let mut retained = lot.quantity - remaining;
            if lot.quantity - retained > remaining {
                retained = retained.next_up();
            }
            let consumed = lot.quantity - retained;
            let total = plan.quantity + consumed;
            if consumed > 0.0 && total > plan.quantity && total <= requested {
                plan.quantity = total;
                plan.retained = Some(retained);
            }
            break;
        }
        plan
    }

    pub(super) fn apply_fifo_sale(
        &mut self,
        plan: FifoSale,
        sell_price: f64,
        fee_rate: f64,
        exit_time: DateTime<Utc>,
        trades: &mut Vec<Trade>,
    ) -> f64 {
        let net_sell_per_unit = sell_price - sell_price * fee_rate;
        let mut record = |lot: &Lot, take: f64| {
            if take > 0.0 {
                trades.push(Trade {
                    entry_time: lot.entry_time,
                    exit_time: Some(exit_time),
                    entry_price: lot.cost_per_unit,
                    exit_price: Some(net_sell_per_unit),
                    quantity: take,
                    pnl: Some((net_sell_per_unit - lot.cost_per_unit) * take),
                });
            }
        };
        for lot in self.lots.drain(..plan.full_lots) {
            record(&lot, lot.quantity);
        }
        if let Some(retained) = plan.retained {
            let lot = self
                .lots
                .first_mut()
                .expect("a planned partial FIFO sale leaves a retained lot");
            debug_assert!(retained > 0.0 && retained < lot.quantity);
            record(lot, lot.quantity - retained);
            lot.quantity = retained;
        }
        self.position_quantity = self.lots.iter().map(|lot| lot.quantity).sum();
        let proceeds = plan.quantity * sell_price;
        let fee = proceeds * fee_rate;
        self.cash += proceeds - fee;
        fee
    }

    pub(super) fn value_at(&self, price: f64) -> f64 {
        self.cash + self.position_quantity * price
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
    pub(super) name: String,
    pub(super) runtime: Box<dyn StrategyRuntime>,
    position_policy: PositionPolicy,
    allocation: Option<f64>,
    model: Box<dyn ExecutionModel>,
    pub(super) portfolio: Portfolio,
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

    pub(super) fn step_with_signal(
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
        let mut open_values = None;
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
            let open_before = (config.twr_method == TwrMethod::OpenLinkedV2)
                .then(|| portfolio.value_at(bar.open));
            portfolio.cash += applied_flow;
            open_values = open_before.map(|before| (before, portfolio.value_at(bar.open)));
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
            let previous_close = *equity.last().unwrap();
            let adjusted = if let Some((before, after)) = open_values {
                // Both marks are before any execution, so its fees and slippage
                // remain in the open-to-close return rather than in the flow.
                let linked = growth_factor(previous_close, before)? * growth_factor(after, value)?;
                ensure!(
                    linked.is_finite(),
                    "Cash-flow-adjusted return is non-finite"
                );
                linked - 1.0
            } else {
                let denominator = previous_close + applied_flow;
                // Preserve the historical calculation, also used without a flow.
                if denominator == 0.0 && value == 0.0 {
                    0.0
                } else {
                    value / denominator - 1.0
                }
            };
            adjusted_returns.push(adjusted);
        }
        equity.push(value);
        *last_timestamp = bar.timestamp;
        Ok(())
    }

    pub(super) fn set_progress_total(&mut self, total: usize) {
        let interval = total.div_ceil(100);
        self.progress = Some(SimulationProgress {
            total,
            interval,
            next_report: interval,
        });
    }

    pub(super) fn report_progress(&mut self, report: &mut impl FnMut(usize)) {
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
                twr_method: self.config.twr_method,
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

fn growth_factor(start: f64, end: f64) -> Result<f64> {
    // A fully withdrawn account is flat until it is funded again.
    if start == 0.0 && end == 0.0 {
        return Ok(1.0);
    }
    ensure!(
        start.is_finite() && start > 0.0 && end.is_finite() && end >= 0.0,
        "Invalid valuation interval for cash-flow-adjusted returns"
    );
    Ok(end / start)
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
mod fifo_tests {
    use super::*;
    use proptest::prelude::*;

    proptest! {
        #[test]
        fn fifo_fills_match_an_integer_conservation_oracle(
            a in 1_u32..100_000,
            b in 1_u32..100_000,
            requested in 1_u32..220_000,
            exponent in -130_i32..130,
        ) {
            // Fixed-point quantities across 78 orders of magnitude, with reciprocal
            // exact binary prices so the integer oracle remains independent and exact.
            let unit = 2_f64.powi(exponent);
            let price = 16.0 / unit;
            let tick = DateTime::from_timestamp(0, 0).unwrap();
            let next = DateTime::from_timestamp(1, 0).unwrap();
            let mut account = Portfolio::new(0.0);
            account.buy(f64::from(a) * unit, 8.0 / unit, tick);
            account.buy(f64::from(b) * unit, 4.0 / unit, next);
            let sold_a = a.min(requested);
            let sold_b = b.min(requested - sold_a);
            let sold = sold_a + sold_b;

            let plan = account.plan_fifo_sale(f64::from(requested) * unit);
            prop_assert_eq!(plan.quantity, f64::from(sold) * unit);
            let mut trades = Vec::new();
            let fee = account.apply_fifo_sale(plan, price, 0.125, next, &mut trades);

            prop_assert_eq!(account.position_quantity, f64::from(a + b - sold) * unit);
            prop_assert_eq!(account.cash, f64::from(sold) * 14.0);
            prop_assert_eq!(fee, f64::from(sold) * 2.0);
            prop_assert_eq!(
                trades.iter().map(|t| (t.entry_time, t.quantity, t.pnl.unwrap())).collect::<Vec<_>>(),
                [(tick, sold_a, 6.0), (next, sold_b, 10.0)]
                    .into_iter().filter(|(_, n, _)| *n > 0)
                    .map(|(time, n, per_unit)| (time, f64::from(n) * unit, f64::from(n) * per_unit))
                    .collect::<Vec<_>>()
            );
        }
    }

    #[test]
    fn fifo_rounds_up_the_retained_lot_without_losing_a_positive_partial_take() {
        let first = DateTime::from_timestamp(0, 0).unwrap();
        let second = DateTime::from_timestamp(1, 0).unwrap();
        let mut account = Portfolio::new(0.0);
        let oldest = 1.0_f64;
        let requested = 0.3_f64;
        account.buy(oldest, 4.0, first);
        account.buy(2.0, 5.0, second);

        let rounded_retained = oldest - requested;
        assert!(oldest - rounded_retained > requested);
        let expected_retained = 0.7000000000000001;
        let actual = oldest - expected_retained;
        assert!(actual > 0.0 && actual < requested);
        let plan = account.plan_fifo_sale(requested);
        assert_eq!(plan.quantity, actual);
        assert_eq!(plan.full_lots, 0);
        assert_eq!(plan.retained, Some(expected_retained));

        let mut trades = Vec::new();
        let fee = account.apply_fifo_sale(plan, 16.0, 0.125, second, &mut trades);
        assert_eq!(fee, actual * 2.0);
        assert_eq!(account.cash, actual * 14.0);
        assert_eq!(account.lots[0].quantity, expected_retained);
        assert_eq!(account.lots[1].quantity, 2.0);
        assert_eq!(trades.len(), 1);
        assert_eq!(trades[0].entry_time, first);
        assert_eq!(trades[0].quantity, actual);
    }

    #[test]
    fn fifo_cannot_sell_a_quantity_too_small_to_decrement_the_first_lot() {
        let tick = DateTime::from_timestamp(0, 0).unwrap();
        let mut account = Portfolio::new(100.0);
        account.buy(2_f64.powi(30), 1.0, tick);
        account.buy(2_f64.powi(-30), 2.0, tick);
        let plan = account.plan_fifo_sale(2_f64.powi(-30));
        assert_eq!(plan.quantity, 0.0);
        let mut trades = Vec::new();
        assert_eq!(
            account.apply_fifo_sale(plan, 1.0, 0.0, tick, &mut trades),
            0.0
        );
        assert!(trades.is_empty());
        assert_eq!(account.cash, 100.0);
        assert_eq!(account.lots.len(), 2);

        // A whole-position exit still removes both lots even when the small one
        // is not separately representable in the rounded aggregate quantity.
        let plan = account.plan_fifo_sale(account.position_quantity);
        let rounded_position = 2_f64.powi(30);
        assert_eq!(plan.quantity, rounded_position);
        account.apply_fifo_sale(plan, 1.0, 0.0, tick, &mut trades);
        assert_eq!(account.cash, 100.0 + rounded_position);
        assert!(!account.has_lots());
        assert_eq!(account.position_quantity, 0.0);
        assert_eq!(trades.len(), 2);
        assert_eq!(trades[0].quantity, rounded_position);
        assert_eq!(trades[1].quantity, 2_f64.powi(-30));
    }
}

#[cfg(test)]
#[path = "reference_trace.rs"]
mod reference_trace;
