mod carry_policy;
mod volume_capped;

use super::{
    ExecutionModel, ExecutionPolicy, MinNotionalScope, OpenContext, OpenOutcome, Remainder,
};
use crate::backtest::{BuyBudget, OrderEvent, Portfolio, Trade};
use crate::strategy::{PositionPolicy, Signal};
use anyhow::{Context, Result};
use chrono::{DateTime, Utc};

pub(super) fn build(
    policy: &ExecutionPolicy,
    fee: f64,
    slippage: f64,
    allocation: Option<f64>,
    initial_cash: f64,
    first_day: chrono::NaiveDate,
) -> Box<dyn ExecutionModel> {
    let mut next_open = NextOpenExecution::new(fee, slippage, allocation, initial_cash, first_day);
    match *policy {
        ExecutionPolicy::NextOpen => Box::new(next_open),
        ExecutionPolicy::NextOpenV2 => {
            next_open.reconcile_fifo = true;
            Box::new(next_open)
        }
        ExecutionPolicy::VolumeCapped {
            version,
            participation,
            remainder,
            min_notional_scope,
        } => {
            next_open.min_notional_scope = min_notional_scope;
            next_open.reconcile_fifo = version == 3;
            Box::new(volume_capped::VolumeCappedExecution::new(
                next_open,
                if version == 3 { 2 } else { version },
                participation,
                remainder,
            ))
        }
    }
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

struct NextOpenExecution {
    trading_fee: f64,
    slippage: f64,
    spent: f64,
    reserve: f64,
    allocation: Option<f64>,
    day: chrono::NaiveDate,
    opening: Option<Opening>,
    /// Next-open fills are never split, so only volume-capped execution sets `Fill`.
    min_notional_scope: MinNotionalScope,
    reconcile_fifo: bool,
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
            min_notional_scope: MinNotionalScope::Order,
            reconcile_fifo: false,
        }
    }

    /// Whether the per-fill minimum stops a fill worth `notional` before fees.
    ///
    /// The comparison allows a relative rounding tolerance: a carried sell quantity is a
    /// difference of floats, so a remainder worth exactly the minimum can price a hair
    /// below it (100/9 - 10 units at 9 is 9.999999999999996, not 10) and would otherwise
    /// be blocked at every open until it expires, stranding the position.
    fn blocks_fill(&self, notional: f64, minimum: f64) -> bool {
        self.min_notional_scope == MinNotionalScope::Fill && below_fill_minimum(notional, minimum)
    }

    /// Whether a buy order's notional is below the minimum. The legacy order scope keeps
    /// its exact comparison; the fill scope uses the same tolerance as `blocks_fill`, so a
    /// carried remainder the carry guard keeps is not then rejected when it is quoted.
    fn below_order_minimum(&self, amount: f64, minimum: f64) -> bool {
        match self.min_notional_scope {
            MinNotionalScope::Order => amount < minimum,
            MinNotionalScope::Fill => below_fill_minimum(amount, minimum),
        }
    }

    /// Whether a carried remainder can never produce a fill that meets the per-fill minimum.
    /// A buy remainder is a fixed notional, so it cannot grow; a sell remainder is a
    /// quantity whose value can rise with the price, so it keeps carrying.
    fn unfillable(&self, order: Order, minimum: f64) -> bool {
        matches!(order, Order::Buy(notional) if self.blocks_fill(notional, minimum))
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
            .then_some(cash / (1.0 + self.trading_fee));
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
        } else if self.below_order_minimum(amount, minimum) {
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
                if ctx.position_policy == PositionPolicy::Single && portfolio.has_lots() =>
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
        let position_floor = if self.reconcile_fifo { 0.0 } else { 1e-9 };
        if position <= position_floor {
            return SellDecision::NoPosition;
        }
        let price = self.sell_price(open);
        let notional = self.sell_notional(position, price, amount);
        if notional < minimum {
            SellDecision::BelowMinimum { price }
        } else {
            SellDecision::Filled {
                price,
                quantity: if self.reconcile_fifo && notional == position * price {
                    position
                } else {
                    self.sell_quantity(notional, price)
                },
            }
        }
    }
}

/// The per-fill minimum comparison. A relative rounding tolerance lets a notional that is
/// the minimum up to float error clear it.
fn below_fill_minimum(notional: f64, minimum: f64) -> bool {
    const TOLERANCE: f64 = 1e-9;
    notional < minimum * (1.0 - TOLERANCE)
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
                let available = quantity.min(self.capacity);
                let sale = model
                    .reconcile_fifo
                    .then(|| self.portfolio.plan_fifo_sale(available));
                let qty = sale.as_ref().map_or(available, |plan| plan.quantity);
                let partial = qty < quantity;
                // A fresh notional sell already met the minimum as a whole order.
                let checked = partial || matches!(order, Order::SellQuantity(_));
                if quantity > 0.0 && checked && model.blocks_fill(qty * price, self.ctx.minimum) {
                    return Ok(Attempt::Remaining(Order::SellQuantity(quantity)));
                }
                if qty > 0.0 || (!model.reconcile_fifo && self.capacity.is_infinite()) {
                    self.capacity -= qty;
                    let fee = if let Some(plan) = sale {
                        self.portfolio.apply_fifo_sale(
                            plan,
                            price,
                            model.trading_fee,
                            self.ctx.exec_bar.timestamp,
                            self.trades,
                        )
                    } else {
                        self.portfolio.sell(
                            qty,
                            price,
                            model.trading_fee,
                            self.ctx.exec_bar.timestamp,
                            self.trades,
                            // Volume-capped fills can be smaller than the legacy lot tolerance.
                            if self.capacity.is_finite() { 0.0 } else { 1e-9 },
                        )
                    };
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
        // A complete fill is the whole order, which already met the minimum above.
        if qty < full_qty && model.blocks_fill(qty * quote.price, self.ctx.minimum) {
            return Ok(Attempt::Remaining(Order::Buy(quote.amount)));
        }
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
            let remaining = match model.min_notional_scope {
                MinNotionalScope::Order => quote.amount * (1.0 - fraction),
                // What is left of the notional after this fill. Scaling by the unfilled
                // fraction can round an exactly-minimum remainder below the minimum
                // (51 * (1 - 1/(51/26)) is 24.999999999999996, not 25).
                MinNotionalScope::Fill => (quote.amount - qty * quote.price).max(0.0),
            };
            Attempt::Remaining(Order::Buy(remaining))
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
