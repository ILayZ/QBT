use super::{BuyBudget, OrderEvent, Portfolio, Trade};
use crate::data::Bar;
use crate::strategy::{PositionPolicy, Signal};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(tag = "model", rename_all = "snake_case", deny_unknown_fields)]
pub enum ExecutionPolicy {
    #[default]
    NextOpen,
    VolumeCapped {
        version: u32,
        participation: f64,
        remainder: Remainder,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(tag = "policy", rename_all = "snake_case", deny_unknown_fields)]
pub enum Remainder {
    Cancel,
    Carry { max_bars: u32 },
}

impl ExecutionPolicy {
    pub fn is_default(&self) -> bool {
        self == &Self::default()
    }

    pub fn validate(&self) -> Result<()> {
        if let Self::VolumeCapped {
            version,
            participation,
            remainder,
        } = self
        {
            ensure!(
                matches!(version, 1 | 2),
                "Unsupported volume_capped version {version}"
            );
            ensure!(
                *participation > 0.0 && *participation <= 1.0,
                "Participation must be in (0, 1]"
            );
            if let Remainder::Carry { max_bars } = remainder {
                ensure!(
                    (1..=1000).contains(max_bars),
                    "Carry max_bars must be in 1..=1000"
                );
            }
        }
        Ok(())
    }

    pub(crate) fn build(
        &self,
        fee: f64,
        slippage: f64,
        allocation: Option<f64>,
        initial_cash: f64,
        first_day: chrono::NaiveDate,
    ) -> Box<dyn ExecutionModel> {
        let next_open = NextOpenExecution::new(fee, slippage, allocation, initial_cash, first_day);
        match *self {
            Self::NextOpen => Box::new(next_open),
            Self::VolumeCapped {
                version,
                participation,
                remainder,
            } => Box::new(VolumeCappedExecution {
                next_open,
                version,
                participation,
                remainder,
                pending: None,
                opening: None,
            }),
        }
    }
}

pub(crate) struct OpenContext<'a> {
    pub signal_bar: &'a Bar,
    pub exec_bar: &'a Bar,
    pub budget: &'a BuyBudget,
    pub minimum: f64,
    pub cash_before_flow: f64,
    pub cap_reserve_by_cash: bool,
    pub position_policy: PositionPolicy,
}

#[derive(Default)]
pub(crate) struct OpenOutcome {
    pub dip_filled: bool,
    pub skipped_buys: usize,
    pub below_minimum_buys: usize,
}

#[derive(Clone, Copy, PartialEq)]
enum Stage {
    Carried,
    Fresh,
    Done,
}

struct Opening {
    capacity: f64,
    outcome: OpenOutcome,
    stage: Stage,
}

pub(crate) trait ExecutionModel {
    /// Start an open and execute only the orders before its first buy.
    fn open_sells(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<()>;

    /// Execute the rest of the open started by `open_sells`.
    fn finish_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome>;

    /// Called once per tradable open, including Hold signals.
    fn on_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome> {
        self.open_sells(signal, ctx, portfolio, trades, record)?;
        self.finish_open(signal, ctx, portfolio, trades, record)
    }

    /// Remaining DipDCA reserve, zero when no allocation is configured.
    fn reserve(&self) -> f64;
}

struct NextOpenExecution {
    trading_fee: f64,
    slippage: f64,
    spent: f64,
    reserve: f64,
    allocation: Option<f64>,
    day: chrono::NaiveDate,
    opening: Option<Opening>,
}

struct BuyQuote {
    price: f64,
    amount: f64,
    fee: f64,
    total_cost: f64,
    spent_after: f64,
}

enum BuyDecision {
    EmptyReserve(BuyQuote),
    DailyLimit(BuyQuote),
    BelowMinimum(BuyQuote),
    InsufficientCash(BuyQuote),
    Filled(BuyQuote),
}

enum SellDecision {
    NoPosition,
    BelowMinimum { price: f64 },
    Filled { price: f64, quantity: f64 },
}

impl NextOpenExecution {
    fn new(
        trading_fee: f64,
        slippage: f64,
        allocation: Option<f64>,
        initial_cash: f64,
        first_day: chrono::NaiveDate,
    ) -> Self {
        Self {
            trading_fee,
            slippage,
            spent: 0.0,
            reserve: allocation.unwrap_or_default().min(initial_cash),
            allocation,
            day: first_day,
            opening: None,
        }
    }

    fn begin_bar(&mut self, timestamp: chrono::DateTime<chrono::Utc>, cash: f64) {
        let day = timestamp.date_naive();
        if day != self.day {
            self.day = day;
            self.spent = 0.0;
            self.reserve = (self.reserve + self.allocation.unwrap_or_default()).min(cash);
        }
    }

    fn buy_decision(
        &self,
        open: f64,
        requested: f64,
        cash: f64,
        minimum: f64,
        budget: &BuyBudget,
        cap_reserve_by_cash: bool,
    ) -> BuyDecision {
        let price = open * (1.0 + self.slippage);
        let fee_factor = if budget.include_fees {
            1.0 + self.trading_fee
        } else {
            1.0
        };
        let remaining = budget.daily_limit.unwrap_or(f64::INFINITY) - self.spent;
        let max_by_limit = remaining / fee_factor;
        let mut amount = requested.min(max_by_limit);
        if self.allocation.is_some() {
            amount = amount.min(self.reserve / (1.0 + self.trading_fee));
        }
        let available_notional = (self.allocation.is_some() && cap_reserve_by_cash)
            .then(|| cash / (1.0 + self.trading_fee));
        if let Some(available) = available_notional {
            amount = amount.min(available);
        }
        let fee = amount * self.trading_fee;
        let total_cost = if budget.include_fees {
            (amount * fee_factor).min(remaining)
        } else {
            amount + fee
        };
        let total_cost = if self.allocation.is_some() {
            total_cost.min(self.reserve)
        } else {
            total_cost
        };
        let total_cost = if available_notional == Some(amount) {
            total_cost.min(cash)
        } else {
            total_cost
        };
        let spent_after = if amount >= max_by_limit {
            budget.daily_limit.unwrap_or(f64::INFINITY)
        } else {
            self.spent + amount * fee_factor
        };
        let quote = BuyQuote {
            price,
            amount,
            fee,
            total_cost,
            spent_after,
        };
        if self.allocation.is_some() && self.reserve == 0.0 {
            BuyDecision::EmptyReserve(quote)
        } else if amount <= 0.0 {
            BuyDecision::DailyLimit(quote)
        } else if amount < minimum {
            BuyDecision::BelowMinimum(quote)
        } else if cash < total_cost {
            BuyDecision::InsufficientCash(quote)
        } else {
            BuyDecision::Filled(quote)
        }
    }

    fn fresh_order(
        &self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &Portfolio,
    ) -> Option<Order> {
        match signal {
            Signal::Sell { amount } => Some(Order::SellNotional(amount)),
            Signal::Hold => None,
            Signal::Buy { .. } | Signal::BuyReserve
                if ctx.position_policy == PositionPolicy::Single && !portfolio.lots.is_empty() =>
            {
                None
            }
            Signal::Buy { amount } if ctx.position_policy == PositionPolicy::Single => {
                Some(Order::Buy(ctx.budget.entry_amount.unwrap_or(amount)))
            }
            Signal::Buy { amount } => Some(Order::Buy(amount)),
            Signal::BuyReserve => Some(Order::Buy(self.reserve / (1.0 + self.trading_fee))),
        }
    }

    fn record_buy(&mut self, quote: &BuyQuote) {
        if self.allocation.is_some() {
            let reserve_cap = self.reserve / (1.0 + self.trading_fee);
            self.reserve = if quote.amount == reserve_cap {
                0.0
            } else {
                (self.reserve - quote.total_cost).max(0.0)
            };
        }
        self.spent = quote.spent_after;
    }

    fn sell_price(&self, open: f64) -> f64 {
        open * (1.0 - self.slippage)
    }

    fn sell_notional(&self, position: f64, sell_price: f64, amount: f64) -> f64 {
        if amount >= f64::MAX / 2.0 {
            position * sell_price
        } else {
            amount.min(position * sell_price)
        }
    }

    fn sell_quantity(&self, notional: f64, sell_price: f64) -> f64 {
        notional / sell_price
    }

    fn sell_decision(&self, open: f64, position: f64, amount: f64, minimum: f64) -> SellDecision {
        if position <= 1e-9 {
            return SellDecision::NoPosition;
        }
        let price = self.sell_price(open);
        let notional = self.sell_notional(position, price, amount);
        if notional < minimum {
            SellDecision::BelowMinimum { price }
        } else {
            SellDecision::Filled {
                price,
                quantity: self.sell_quantity(notional, price),
            }
        }
    }
}

#[derive(Clone, Copy)]
enum Order {
    Buy(f64),
    SellNotional(f64),
    SellQuantity(f64),
}

impl Order {
    fn side(self) -> &'static str {
        match self {
            Self::Buy(_) => "buy",
            Self::SellNotional(_) | Self::SellQuantity(_) => "sell",
        }
    }

    fn price(self, model: &NextOpenExecution, open: f64) -> f64 {
        match self {
            Self::Buy(_) => open * (1.0 + model.slippage),
            _ => model.sell_price(open),
        }
    }
}

enum Attempt {
    Complete,
    Rejected,
    Remaining(Order),
}

struct TradingOpen<'a, 'b> {
    ctx: &'a OpenContext<'b>,
    portfolio: &'a mut Portfolio,
    trades: &'a mut Vec<Trade>,
    record: &'a mut dyn FnMut(OrderEvent) -> Result<()>,
    outcome: OpenOutcome,
    capacity: f64,
    signal_time: DateTime<Utc>,
}

impl<'a, 'b> TradingOpen<'a, 'b> {
    fn new(
        ctx: &'a OpenContext<'b>,
        portfolio: &'a mut Portfolio,
        trades: &'a mut Vec<Trade>,
        record: &'a mut dyn FnMut(OrderEvent) -> Result<()>,
        capacity: f64,
    ) -> Self {
        Self {
            ctx,
            portfolio,
            trades,
            record,
            capacity,
            outcome: OpenOutcome::default(),
            signal_time: ctx.signal_bar.timestamp,
        }
    }

    fn resume(
        ctx: &'a OpenContext<'b>,
        portfolio: &'a mut Portfolio,
        trades: &'a mut Vec<Trade>,
        record: &'a mut dyn FnMut(OrderEvent) -> Result<()>,
        opening: Option<Opening>,
    ) -> Result<(Self, Stage)> {
        let Opening {
            capacity,
            outcome,
            stage,
        } = opening.context("finish_open requires open_sells first")?;
        let mut open = Self::new(ctx, portfolio, trades, record, capacity);
        open.outcome = outcome;
        Ok((open, stage))
    }

    fn suspend(self, stage: Stage) -> Opening {
        Opening {
            capacity: self.capacity,
            outcome: self.outcome,
            stage,
        }
    }

    fn event(
        &mut self,
        order: Order,
        status: &'static str,
        price: f64,
        quantity: f64,
        fee: f64,
    ) -> Result<()> {
        (self.record)(OrderEvent {
            signal_time: self.signal_time,
            execution_time: self.ctx.exec_bar.timestamp,
            side: order.side(),
            status,
            price,
            quantity,
            fee,
            cash: self.portfolio.cash,
        })
    }

    fn execute(&mut self, model: &mut NextOpenExecution, order: Order) -> Result<Attempt> {
        let open = self.ctx.exec_bar.open;
        let position = self.portfolio.position_quantity;
        let decision = match order {
            Order::Buy(requested) => return self.buy(model, requested),
            Order::SellNotional(amount) => {
                model.sell_decision(open, position, amount, self.ctx.minimum)
            }
            Order::SellQuantity(remaining) => SellDecision::Filled {
                price: model.sell_price(open),
                quantity: remaining.min(position),
            },
        };
        match decision {
            SellDecision::NoPosition => Ok(Attempt::Rejected),
            SellDecision::BelowMinimum { price } => {
                self.event(order, "below_min_notional", price, 0.0, 0.0)?;
                Ok(Attempt::Rejected)
            }
            SellDecision::Filled { price, quantity } => {
                let qty = quantity.min(self.capacity);
                let partial = qty < quantity;
                if qty > 0.0 || self.capacity.is_infinite() {
                    self.capacity -= qty;
                    let fee = self.portfolio.sell(
                        qty,
                        price,
                        model.trading_fee,
                        self.ctx.exec_bar.timestamp,
                        self.trades,
                        // Volume-capped fills can be smaller than the legacy lot tolerance.
                        if self.capacity.is_finite() { 0.0 } else { 1e-9 },
                    );
                    self.event(
                        order,
                        if partial { "partial" } else { "filled" },
                        price,
                        qty,
                        fee,
                    )?;
                }
                Ok(if partial {
                    Attempt::Remaining(Order::SellQuantity(quantity - qty))
                } else {
                    Attempt::Complete
                })
            }
        }
    }

    fn buy(&mut self, model: &mut NextOpenExecution, requested: f64) -> Result<Attempt> {
        let open = self.ctx.exec_bar.open;
        let order = Order::Buy(requested);
        let decision = model.buy_decision(
            open,
            requested,
            self.portfolio.cash,
            self.ctx.minimum,
            self.ctx.budget,
            self.ctx.cap_reserve_by_cash,
        );
        let (quote, rejection) = match decision {
            BuyDecision::EmptyReserve(q) => (q, Some("empty_reserve")),
            BuyDecision::DailyLimit(q) => (q, Some("daily_limit")),
            BuyDecision::BelowMinimum(q) => {
                self.outcome.below_minimum_buys += 1;
                (q, Some("below_min_notional"))
            }
            BuyDecision::InsufficientCash(q) => (q, Some("insufficient_cash")),
            BuyDecision::Filled(q) => (q, None),
        };
        if let Some(reason) = rejection {
            self.outcome.skipped_buys += 1;
            self.event(order, reason, quote.price, 0.0, 0.0)?;
            return Ok(Attempt::Rejected);
        }
        let full_qty = quote.amount / quote.price;
        let qty = full_qty.min(self.capacity);
        if qty == 0.0 && self.capacity.is_finite() {
            return Ok(Attempt::Remaining(Order::Buy(quote.amount)));
        }
        self.capacity -= qty;
        let partial = qty < full_qty;
        let fraction = if partial { qty / full_qty } else { 1.0 };
        let cost = quote.total_cost * fraction;
        self.portfolio.cash -= cost;
        if partial {
            let fee_factor = if self.ctx.budget.include_fees {
                1.0 + model.trading_fee
            } else {
                1.0
            };
            model.spent += quote.amount * fraction * fee_factor;
            if model.allocation.is_some() {
                model.reserve -= cost;
            }
        } else {
            model.record_buy(&quote);
        }
        self.outcome.dip_filled |= model.allocation.is_some();
        self.portfolio.buy(
            qty,
            quote.price * (1.0 + model.trading_fee),
            self.ctx.exec_bar.timestamp,
        );
        self.event(
            order,
            if partial { "partial" } else { "filled" },
            quote.price,
            qty,
            quote.fee * fraction,
        )?;
        Ok(if partial {
            Attempt::Remaining(Order::Buy(quote.amount * (1.0 - fraction)))
        } else {
            Attempt::Complete
        })
    }
}

impl NextOpenExecution {
    fn fresh(&mut self, signal: Signal, open: &mut TradingOpen<'_, '_>) -> Result<()> {
        if let Some(order) = self.fresh_order(signal, open.ctx, open.portfolio) {
            open.execute(self, order)?;
        }
        Ok(())
    }
}

impl ExecutionModel for NextOpenExecution {
    fn open_sells(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<()> {
        self.begin_bar(ctx.exec_bar.timestamp, ctx.cash_before_flow);
        let mut open = TradingOpen::new(ctx, portfolio, trades, record, f64::INFINITY);
        let stage = if matches!(signal, Signal::Sell { .. }) {
            self.fresh(signal, &mut open)?;
            Stage::Done
        } else {
            Stage::Fresh
        };
        self.opening = Some(open.suspend(stage));
        Ok(())
    }

    fn finish_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome> {
        let (mut open, stage) =
            TradingOpen::resume(ctx, portfolio, trades, record, self.opening.take())?;
        if stage == Stage::Fresh {
            self.fresh(signal, &mut open)?;
        }
        Ok(open.outcome)
    }

    fn reserve(&self) -> f64 {
        self.reserve
    }
}

struct Pending {
    order: Order,
    attempts_left: u32,
    signal_time: DateTime<Utc>,
}

struct VolumeCappedExecution {
    next_open: NextOpenExecution,
    version: u32,
    participation: f64,
    remainder: Remainder,
    pending: Option<Pending>,
    opening: Option<Opening>,
}

impl VolumeCappedExecution {
    /// Execute the carried order and report whether the fresh signal still runs.
    fn carried(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        open: &mut TradingOpen<'_, '_>,
    ) -> Result<Stage> {
        let Some(mut pending) = self.pending.take() else {
            return Ok(Stage::Fresh);
        };
        open.signal_time = pending.signal_time;
        let same_side = matches!(
            (pending.order, signal),
            (Order::Buy(_), Signal::Buy { .. } | Signal::BuyReserve)
                | (Order::SellQuantity(_), Signal::Sell { .. })
        );
        if self.version == 2 && signal.is_action() && !same_side {
            let price = pending.order.price(&self.next_open, ctx.exec_bar.open);
            open.event(pending.order, "cancelled", price, 0.0, 0.0)?;
            open.signal_time = ctx.signal_bar.timestamp;
            return Ok(Stage::Fresh);
        }
        let remaining = match open.execute(&mut self.next_open, pending.order)? {
            Attempt::Complete => None,
            Attempt::Remaining(order) => Some(order),
            Attempt::Rejected => Some(pending.order),
        };
        if let Some(remaining) = remaining {
            pending.attempts_left -= 1;
            let price = remaining.price(&self.next_open, ctx.exec_bar.open);
            if pending.attempts_left == 0 {
                open.event(remaining, "expired", price, 0.0, 0.0)?;
            } else if signal.is_action() && !same_side {
                open.event(remaining, "cancelled", price, 0.0, 0.0)?;
            } else {
                pending.order = remaining;
                self.pending = Some(pending);
            }
        }
        open.signal_time = ctx.signal_bar.timestamp;
        Ok(if same_side { Stage::Done } else { Stage::Fresh })
    }

    fn fresh(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        open: &mut TradingOpen<'_, '_>,
    ) -> Result<()> {
        if let Some(order) = self.next_open.fresh_order(signal, ctx, open.portfolio)
            && let Attempt::Remaining(remaining) = open.execute(&mut self.next_open, order)?
        {
            match self.remainder {
                Remainder::Cancel => open.event(
                    remaining,
                    "expired",
                    remaining.price(&self.next_open, ctx.exec_bar.open),
                    0.0,
                    0.0,
                )?,
                Remainder::Carry { max_bars } => {
                    self.pending = Some(Pending {
                        order: remaining,
                        attempts_left: max_bars,
                        signal_time: open.signal_time,
                    })
                }
            }
        }
        Ok(())
    }
}

impl ExecutionModel for VolumeCappedExecution {
    fn open_sells(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<()> {
        self.next_open
            .begin_bar(ctx.exec_bar.timestamp, ctx.cash_before_flow);
        let mut open = TradingOpen::new(
            ctx,
            portfolio,
            trades,
            record,
            self.participation * ctx.signal_bar.volume,
        );
        let carried_buy = matches!(
            self.pending,
            Some(Pending {
                order: Order::Buy(_),
                ..
            })
        );
        let cancel_before_sell = self.version == 2 && matches!(signal, Signal::Sell { .. });
        let mut stage = if carried_buy && !cancel_before_sell {
            Stage::Carried
        } else {
            self.carried(signal, ctx, &mut open)?
        };
        if stage == Stage::Fresh && matches!(signal, Signal::Sell { .. }) {
            self.fresh(signal, ctx, &mut open)?;
            stage = Stage::Done;
        }
        self.opening = Some(open.suspend(stage));
        Ok(())
    }

    fn finish_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome> {
        let (mut open, mut stage) =
            TradingOpen::resume(ctx, portfolio, trades, record, self.opening.take())?;
        if stage == Stage::Carried {
            stage = self.carried(signal, ctx, &mut open)?;
        }
        if stage == Stage::Fresh {
            self.fresh(signal, ctx, &mut open)?;
        }
        Ok(open.outcome)
    }

    fn reserve(&self) -> f64 {
        self.next_open.reserve()
    }
}

#[cfg(test)]
mod tests {
    use super::super::{
        BacktestConfig, BacktestResult, Backtester, BuyBudget, ExecutionPolicy, OrderEvent,
        Remainder, StrategyRun,
    };
    use crate::data::{Bar, PriceSeries};
    use crate::strategy::{BarContext, PositionPolicy, Signal, StrategyRuntime};
    use chrono::{TimeZone, Timelike, Utc};

    struct Scripted(Vec<Signal>);

    impl StrategyRuntime for Scripted {
        fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
            self.0.get(context.index).copied().unwrap_or(Signal::Hold)
        }
    }

    fn fixture() -> PriceSeries {
        PriceSeries::from_path(
            std::path::Path::new(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../data/thin-volume-hourly.csv"
            )),
            "TEST".into(),
        )
        .unwrap()
    }

    fn near(actual: f64, expected: f64) {
        assert!((actual - expected).abs() <= 1e-9, "{actual} != {expected}");
    }

    fn reconcile(series: &PriceSeries, result: &BacktestResult, orders: &[OrderEvent]) {
        let mut cash = result.initial_capital;
        let mut position = 0.0;
        let mut orders = orders.iter().peekable();
        let mut fills = 0;
        for (bar, equity) in series.bars.iter().zip(&result.equity_curve) {
            while let Some(order) = orders.next_if(|o| o.execution_time == bar.timestamp) {
                let quantity = if order.side == "buy" {
                    order.quantity
                } else {
                    -order.quantity
                };
                cash -= quantity * order.price + order.fee;
                position += quantity;
                near(cash, order.cash);
                fills += usize::from(order.quantity > 0.0);
            }
            near((equity - cash) / bar.close, position);
            near(*equity, cash + position * bar.close);
        }
        assert!(orders.next().is_none());
        assert_eq!(result.executed_orders, Some(fills));
    }

    fn simulate(
        series: &PriceSeries,
        signals: Vec<Signal>,
        remainder: Remainder,
        budget: BuyBudget,
        fee: f64,
        allocation: Option<f64>,
    ) -> (Vec<OrderEvent>, BacktestResult) {
        simulate_version(1, series, signals, remainder, budget, fee, allocation)
    }

    fn simulate_version(
        version: u32,
        series: &PriceSeries,
        signals: Vec<Signal>,
        remainder: Remainder,
        budget: BuyBudget,
        fee: f64,
        allocation: Option<f64>,
    ) -> (Vec<OrderEvent>, BacktestResult) {
        let config = BacktestConfig {
            execution: ExecutionPolicy::VolumeCapped {
                version,
                participation: 0.5,
                remainder,
            },
            slippage: 0.0,
            trading_fee: fee,
            ..Default::default()
        };
        let mut run = StrategyRun::benchmark("Scripted", Box::new(Scripted(signals)));
        run.allocation = allocation;
        let mut ledger = Vec::new();
        let result = Backtester::new(config)
            .run_with_runtime(
                series,
                run,
                &budget,
                0,
                |event| {
                    ledger.push(event);
                    Ok(())
                },
                |_| {},
            )
            .unwrap();
        reconcile(series, &result, &ledger);
        (ledger, result)
    }

    fn assert_rows(orders: &[OrderEvent], rows: &[(u32, u32, &str, &str, f64, f64, f64)]) {
        assert_eq!(orders.len(), rows.len());
        for (order, &(signal, exec, side, status, price, quantity, cash)) in orders.iter().zip(rows)
        {
            assert_eq!(order.signal_time.hour(), signal);
            assert_eq!(order.execution_time.hour(), exec);
            assert_eq!((order.side, order.status), (side, status));
            near(order.price, price);
            near(order.quantity, quantity);
            near(order.cash, cash);
        }
    }

    const BUY: Signal = Signal::Buy { amount: 100.0 };
    const SELL: Signal = Signal::Sell { amount: f64::MAX };
    const CARRY: Remainder = Remainder::Carry { max_bars: 2 };

    #[test]
    fn carry_expires_after_two_extra_opens_and_ignores_same_side_signals() {
        for signals in [vec![BUY], vec![BUY, BUY, BUY]] {
            let (ledger, _) = simulate(&fixture(), signals, CARRY, BuyBudget::default(), 0.0, None);
            assert_rows(
                &ledger,
                &[
                    (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                    (0, 2, "buy", "partial", 10.0, 1.0, 9970.0),
                    (0, 3, "buy", "expired", 10.0, 0.0, 9970.0),
                ],
            );
        }
    }

    #[test]
    fn cancel_expires_at_the_first_open() {
        let (ledger, _) = simulate(
            &fixture(),
            vec![BUY],
            Remainder::Cancel,
            BuyBudget::default(),
            0.0,
            None,
        );
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                (0, 1, "buy", "expired", 10.0, 0.0, 9980.0),
            ],
        );
    }

    #[test]
    fn opposite_signal_cancels_the_remainder_and_shares_the_open_capacity() {
        let (ledger, _) = simulate(
            &fixture(),
            vec![BUY, SELL],
            CARRY,
            BuyBudget::default(),
            0.0,
            None,
        );
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                (0, 2, "buy", "partial", 10.0, 1.0, 9970.0),
                (0, 2, "buy", "cancelled", 10.0, 0.0, 9970.0),
                (1, 4, "sell", "filled", 10.0, 3.0, 10000.0),
            ],
        );
    }

    #[test]
    fn v2_cancels_the_carried_buy_before_the_fresh_sell_uses_full_capacity() {
        let mut series = fixture();
        series.bars[1].volume = 4.0;
        for version in [1, 2] {
            let (ledger, _) = simulate_version(
                version,
                &series,
                vec![BUY, SELL],
                CARRY,
                BuyBudget::default(),
                0.0,
                None,
            );
            let expected: &[_] = if version == 1 {
                &[
                    (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                    (0, 2, "buy", "partial", 10.0, 2.0, 9960.0),
                    (0, 2, "buy", "cancelled", 10.0, 0.0, 9960.0),
                    (1, 4, "sell", "filled", 10.0, 4.0, 10000.0),
                ]
            } else {
                &[
                    (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                    (0, 2, "buy", "cancelled", 10.0, 0.0, 9980.0),
                    (1, 2, "sell", "filled", 10.0, 2.0, 10000.0),
                ]
            };
            assert_rows(&ledger, expected);
            assert_eq!(
                ledger
                    .iter()
                    .find(|order| order.status == "cancelled")
                    .unwrap()
                    .fee,
                0.0
            );
        }
    }

    #[test]
    fn v2_cancels_the_carried_sell_before_the_fresh_buy_uses_full_capacity() {
        let mut series = fixture();
        series.bars[0].volume = 20.0;
        series.bars[2].volume = 8.0;
        let (ledger, _) = simulate_version(
            2,
            &series,
            vec![BUY, SELL, Signal::Buy { amount: 40.0 }],
            CARRY,
            BuyBudget::default(),
            0.0,
            None,
        );
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
                (1, 2, "sell", "partial", 10.0, 1.0, 9910.0),
                (1, 3, "sell", "cancelled", 10.0, 0.0, 9910.0),
                (2, 3, "buy", "filled", 10.0, 4.0, 9870.0),
            ],
        );
    }

    #[test]
    fn partial_sell_carries_quantity_across_a_price_change() {
        let mut series = fixture();
        series.bars[0].volume = 20.0;
        series.bars[2].volume = 18.0;
        let bar = &mut series.bars[3];
        bar.open = 15.0;
        bar.high = 15.0;
        let (ledger, _) = simulate(
            &series,
            vec![BUY, SELL],
            CARRY,
            BuyBudget::default(),
            0.01,
            None,
        );
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "filled", 10.0, 10.0, 9899.0),
                (1, 2, "sell", "partial", 10.0, 1.0, 9908.9),
                (1, 3, "sell", "filled", 15.0, 9.0, 10042.55),
            ],
        );
    }

    #[test]
    fn small_volume_sales_debit_the_position_for_every_fill() {
        let mut series = fixture();
        series.bars[1].volume = 1e-9;
        let (ledger, result) = simulate(
            &series,
            vec![Signal::Buy { amount: 10.0 }, SELL],
            Remainder::Cancel,
            BuyBudget::default(),
            0.0,
            None,
        );
        assert_eq!(ledger[1].quantity, 5e-10);
        assert_eq!(result.trade_log.len(), 1);
        assert_eq!(result.trade_log[0].quantity, ledger[1].quantity);
    }

    #[test]
    fn partial_reserve_buy_uses_only_the_filled_cost() {
        let (ledger, result) = simulate(
            &fixture(),
            vec![Signal::BuyReserve],
            Remainder::Cancel,
            BuyBudget::default(),
            0.01,
            Some(100.0),
        );
        near(ledger[0].fee, 0.2);
        near(result.dip_reserve.unwrap(), 79.8);
    }

    #[test]
    fn partial_buy_spends_only_the_filled_daily_allowance() {
        let mut series = fixture();
        series.bars[1].volume = 20.0;
        for include_fees in [true, false] {
            let budget = BuyBudget {
                daily_limit: Some(50.0),
                include_fees,
                ..Default::default()
            };
            let (orders, _) = simulate(
                &series,
                vec![BUY, BUY, BUY],
                Remainder::Cancel,
                budget,
                0.01,
                None,
            );
            assert_eq!(
                orders.iter().map(|o| o.status).collect::<Vec<_>>(),
                ["partial", "expired", "filled", "daily_limit"]
            );
            let spent = orders
                .iter()
                .map(|o| o.price * o.quantity + if include_fees { o.fee } else { 0.0 })
                .sum();
            near(spent, 50.0);
        }
    }

    #[test]
    fn invalid_volume_policies_fail_before_simulation() {
        for (version, participation, max_bars) in [
            (0, 0.5, 1),
            (3, 0.5, 1),
            (1, 0.0, 1),
            (1, 1.5, 1),
            (1, 0.5, 0),
            (1, 0.5, 1001),
        ] {
            let config = BacktestConfig {
                execution: ExecutionPolicy::VolumeCapped {
                    version,
                    participation,
                    remainder: Remainder::Carry { max_bars },
                },
                ..Default::default()
            };
            let run = StrategyRun::benchmark("invalid", Box::new(Scripted(vec![BUY])));
            assert!(
                Backtester::new(config)
                    .run_with_runtime(
                        &fixture(),
                        run,
                        &BuyBudget::default(),
                        0,
                        |_| panic!("unexpected order"),
                        |_| panic!("simulation started")
                    )
                    .is_err()
            );
        }
    }

    #[test]
    fn buy_signal_with_reserve_caps_notional_and_matches_cash_debit() {
        let bar = |hour: u32, price: f64| Bar {
            timestamp: Utc.with_ymd_and_hms(2025, 1, 1, hour, 0, 0).unwrap(),
            open: price,
            high: price,
            low: price,
            close: price,
            volume: 1.0,
        };
        let series = PriceSeries {
            symbol: "TEST".into(),
            bars: vec![bar(0, 100.0), bar(1, 100.0)],
        };
        let config = BacktestConfig {
            initial_capital: 1_000.0,
            trading_fee: 0.01,
            slippage: 0.0,
            ..BacktestConfig::default()
        };
        let reserve = 100.0;

        for include_fees in [false, true] {
            let mut orders: Vec<OrderEvent> = Vec::new();
            let result = Backtester::new(config.clone())
                .run_with_runtime(
                    &series,
                    StrategyRun {
                        name: "CustomReserve",
                        strategy: None,
                        runtime: Box::new(Scripted(vec![Signal::Buy { amount: 500.0 }])),
                        position_policy: PositionPolicy::Accumulate,
                        allocation: Some(reserve),
                    },
                    &BuyBudget {
                        include_fees,
                        ..BuyBudget::default()
                    },
                    0,
                    |event| {
                        orders.push(event);
                        Ok(())
                    },
                    |_| {},
                )
                .unwrap();

            reconcile(&series, &result, &orders);
            assert_eq!(orders.len(), 1);
            let order = &orders[0];
            assert_eq!(order.status, "filled");
            let debited = config.initial_capital - order.cash;
            assert!(
                debited <= reserve + 1e-12,
                "debited {debited} exceeded reserve {reserve}"
            );
            let paid_for = order.quantity * order.price + order.fee;
            assert!(
                (debited - paid_for).abs() < 1e-9,
                "debited {debited} did not match quantity * price + fee ({paid_for})"
            );
            assert_eq!(result.dip_reserve, Some(0.0));
        }
    }
}
