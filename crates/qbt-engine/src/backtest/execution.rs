use super::{BuyBudget, OrderEvent, Portfolio, Trade};
use crate::data::Bar;
use crate::strategy::{PositionPolicy, Signal};
use anyhow::Result;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(tag = "model", rename_all = "snake_case", deny_unknown_fields)]
pub enum ExecutionPolicy {
    #[default]
    NextOpen,
}

impl ExecutionPolicy {
    pub fn is_default(&self) -> bool {
        self == &Self::default()
    }

    pub(crate) fn build(
        &self,
        fee: f64,
        slippage: f64,
        allocation: Option<f64>,
        initial_cash: f64,
        first_day: chrono::NaiveDate,
    ) -> Box<dyn ExecutionModel> {
        match self {
            Self::NextOpen => Box::new(NextOpenExecution::new(
                fee,
                slippage,
                allocation,
                initial_cash,
                first_day,
            )),
        }
    }
}

pub(crate) struct OpenContext<'a> {
    pub signal_bar: &'a Bar,
    pub exec_bar: &'a Bar,
    pub budget: &'a BuyBudget,
    pub minimum: f64,
    pub position_policy: PositionPolicy,
}

#[derive(Default)]
pub(crate) struct OpenOutcome {
    pub dip_filled: bool,
    pub skipped_buys: usize,
    pub below_minimum_buys: usize,
}

pub(crate) trait ExecutionModel {
    /// Called once per tradable open, including Hold signals.
    fn on_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome>;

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

impl ExecutionModel for NextOpenExecution {
    fn on_open(
        &mut self,
        signal: Signal,
        ctx: &OpenContext<'_>,
        portfolio: &mut Portfolio,
        trades: &mut Vec<Trade>,
        record: &mut dyn FnMut(OrderEvent) -> Result<()>,
    ) -> Result<OpenOutcome> {
        self.begin_bar(ctx.exec_bar.timestamp, portfolio.cash);
        let exec_price = ctx.exec_bar.open;
        let exec_ts = ctx.exec_bar.timestamp;
        let event = |side, status, price, quantity, fee, cash| OrderEvent {
            signal_time: ctx.signal_bar.timestamp,
            execution_time: exec_ts,
            side,
            status,
            price,
            quantity,
            fee,
            cash,
        };
        let mut outcome = OpenOutcome::default();
        match signal {
            Signal::Buy { .. } | Signal::BuyReserve
                if ctx.position_policy != PositionPolicy::Single || portfolio.lots.is_empty() =>
            {
                let requested = match signal {
                    Signal::Buy { amount } if ctx.position_policy == PositionPolicy::Single => {
                        ctx.budget.entry_amount.unwrap_or(amount)
                    }
                    Signal::Buy { amount } => amount,
                    _ => self.reserve / (1.0 + self.trading_fee),
                };
                let decision = self.buy_decision(
                    exec_price,
                    requested,
                    portfolio.cash,
                    ctx.minimum,
                    ctx.budget,
                );
                match decision {
                    BuyDecision::EmptyReserve(quote) => {
                        outcome.skipped_buys += 1;
                        record(event(
                            "buy",
                            "empty_reserve",
                            quote.price,
                            0.0,
                            0.0,
                            portfolio.cash,
                        ))?;
                    }
                    BuyDecision::DailyLimit(quote) => {
                        outcome.skipped_buys += 1;
                        record(event(
                            "buy",
                            "daily_limit",
                            quote.price,
                            0.0,
                            0.0,
                            portfolio.cash,
                        ))?;
                    }
                    BuyDecision::BelowMinimum(quote) => {
                        outcome.skipped_buys += 1;
                        outcome.below_minimum_buys += 1;
                        record(event(
                            "buy",
                            "below_min_notional",
                            quote.price,
                            0.0,
                            0.0,
                            portfolio.cash,
                        ))?;
                    }
                    BuyDecision::InsufficientCash(quote) => {
                        outcome.skipped_buys += 1;
                        record(event(
                            "buy",
                            "insufficient_cash",
                            quote.price,
                            0.0,
                            0.0,
                            portfolio.cash,
                        ))?;
                    }
                    BuyDecision::Filled(quote) => {
                        portfolio.cash -= quote.total_cost;
                        if self.allocation.is_some() {
                            outcome.dip_filled = true;
                        }
                        self.record_buy(&quote);
                        let qty = quote.amount / quote.price;
                        record(event(
                            "buy",
                            "filled",
                            quote.price,
                            qty,
                            quote.fee,
                            portfolio.cash,
                        ))?;
                        let cost_per_unit = quote.price * (1.0 + self.trading_fee);
                        portfolio.buy(qty, cost_per_unit, exec_ts);
                    }
                }
            }
            Signal::Sell { amount } => {
                match self.sell_decision(
                    exec_price,
                    portfolio.position_quantity,
                    amount,
                    ctx.minimum,
                ) {
                    SellDecision::NoPosition => {}
                    SellDecision::BelowMinimum { price } => {
                        record(event(
                            "sell",
                            "below_min_notional",
                            price,
                            0.0,
                            0.0,
                            portfolio.cash,
                        ))?;
                    }
                    SellDecision::Filled { price, quantity } => {
                        let fee =
                            portfolio.sell(quantity, price, self.trading_fee, exec_ts, trades);
                        record(event(
                            "sell",
                            "filled",
                            price,
                            quantity,
                            fee,
                            portfolio.cash,
                        ))?;
                    }
                }
            }
            Signal::Buy { .. } | Signal::BuyReserve | Signal::Hold => {}
        }
        Ok(outcome)
    }

    fn reserve(&self) -> f64 {
        self.reserve
    }
}

#[cfg(test)]
mod tests {
    use super::super::{BacktestConfig, Backtester, BuyBudget, OrderEvent, StrategyRun};
    use crate::data::{Bar, PriceSeries};
    use crate::strategy::{BarContext, PositionPolicy, Signal, StrategyRuntime};
    use chrono::{TimeZone, Utc};

    struct OversizedBuyRuntime {
        amount: f64,
    }

    impl StrategyRuntime for OversizedBuyRuntime {
        fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
            if context.index == 0 {
                Signal::Buy {
                    amount: self.amount,
                }
            } else {
                Signal::Hold
            }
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
                        runtime: Box::new(OversizedBuyRuntime { amount: 500.0 }),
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
