use super::carry_policy::{CarryAction, Side, carry_action};
use super::{
    Attempt, ExecutionModel, NextOpenExecution, OpenContext, OpenOutcome, Opening, Order,
    Remainder, Stage, TradingOpen,
};
use crate::backtest::{OrderEvent, Portfolio, Trade};
use crate::strategy::Signal;
use anyhow::Result;
use chrono::{DateTime, Utc};

fn order_side(order: Order) -> Side {
    // Carry stores only remainders: a notional sell becomes SellQuantity.
    match order {
        Order::Buy(_) => Side::Buy,
        Order::SellNotional(_) | Order::SellQuantity(_) => Side::Sell,
    }
}

fn signal_side(signal: Signal) -> Option<Side> {
    match signal {
        Signal::Buy { .. } | Signal::BuyReserve => Some(Side::Buy),
        Signal::Sell { .. } => Some(Side::Sell),
        Signal::Hold => None,
    }
}

struct Pending {
    order: Order,
    attempts_left: u32,
    signal_time: DateTime<Utc>,
}

pub(super) struct VolumeCappedExecution {
    next_open: NextOpenExecution,
    version: u32,
    participation: f64,
    remainder: Remainder,
    pending: Option<Pending>,
    opening: Option<Opening>,
}

impl VolumeCappedExecution {
    pub(super) fn new(
        next_open: NextOpenExecution,
        version: u32,
        participation: f64,
        remainder: Remainder,
    ) -> Self {
        Self {
            next_open,
            version,
            participation,
            remainder,
            pending: None,
            opening: None,
        }
    }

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
        let pending_side = Some(order_side(pending.order));
        let fresh_side = signal_side(signal);
        let same_side = pending_side == fresh_side;
        if carry_action(self.version, pending_side, fresh_side) == CarryAction::CancelBeforeFill {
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
            if pending.attempts_left == 0 || self.next_open.unfillable(remaining, ctx.minimum) {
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
                Remainder::Carry { max_bars }
                    if !self.next_open.unfillable(remaining, ctx.minimum) =>
                {
                    self.pending = Some(Pending {
                        order: remaining,
                        attempts_left: max_bars,
                        signal_time: open.signal_time,
                    })
                }
                Remainder::Cancel | Remainder::Carry { .. } => open.event(
                    remaining,
                    "expired",
                    remaining.price(&self.next_open, ctx.exec_bar.open),
                    0.0,
                    0.0,
                )?,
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
        let action = carry_action(
            self.version,
            self.pending
                .as_ref()
                .map(|pending| order_side(pending.order)),
            signal_side(signal),
        );
        let mut stage = if action == CarryAction::DeferToBuyPass {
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

    #[cfg(test)]
    fn reference_pending(&self) -> Option<(&'static str, i64, f64, u32)> {
        self.pending.as_ref().map(|pending| {
            let remaining = match pending.order {
                Order::Buy(n) | Order::SellQuantity(n) => n,
                Order::SellNotional(_) => unreachable!("carried sells store quantity"),
            };
            (
                pending.order.side(),
                pending.signal_time.timestamp(),
                remaining,
                pending.attempts_left,
            )
        })
    }

    fn reserve(&self) -> f64 {
        self.next_open.reserve()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracted_carry_policy_matches_previous_runtime_guards() {
        for version in [1, 2] {
            for pending in [None, Some(Order::Buy(1.0)), Some(Order::SellQuantity(1.0))] {
                for signal in [
                    Signal::Hold,
                    Signal::Buy { amount: 1.0 },
                    Signal::BuyReserve,
                    Signal::Sell { amount: 1.0 },
                ] {
                    let actual =
                        carry_action(version, pending.map(order_side), signal_side(signal));
                    let was_deferred = matches!(pending, Some(Order::Buy(_)))
                        && !(version == 2 && matches!(signal, Signal::Sell { .. }));
                    let was_same_side = matches!(
                        (pending, signal),
                        (Some(Order::Buy(_)), Signal::Buy { .. } | Signal::BuyReserve)
                            | (Some(Order::SellQuantity(_)), Signal::Sell { .. })
                    );
                    let was_canceled =
                        pending.is_some() && version == 2 && signal.is_action() && !was_same_side;
                    assert_eq!(actual == CarryAction::DeferToBuyPass, was_deferred);
                    assert_eq!(actual == CarryAction::CancelBeforeFill, was_canceled);
                }
            }
        }
    }
}
