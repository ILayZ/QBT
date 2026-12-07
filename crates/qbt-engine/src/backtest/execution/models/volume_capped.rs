use super::{
    Attempt, ExecutionModel, NextOpenExecution, OpenContext, OpenOutcome, Opening, Order,
    Remainder, Stage, TradingOpen,
};
use crate::backtest::{OrderEvent, Portfolio, Trade};
use crate::strategy::Signal;
use anyhow::Result;
use chrono::{DateTime, Utc};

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
