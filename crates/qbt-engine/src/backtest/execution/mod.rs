mod models;

use super::{BuyBudget, OrderEvent, Portfolio, Trade};
use crate::data::Bar;
use crate::strategy::{PositionPolicy, Signal};
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(tag = "model", rename_all = "snake_case", deny_unknown_fields)]
pub enum ExecutionPolicy {
    #[default]
    NextOpen,
    /// Next-open execution with reconciled FIFO sell quantities (opt-in).
    NextOpenV2,
    VolumeCapped {
        version: u32,
        participation: f64,
        remainder: Remainder,
        /// What `budget.min_notional` applies to. Omitted from saved policies when it is
        /// the legacy `order` scope, so manifests written before it existed replay unchanged.
        #[serde(default, skip_serializing_if = "MinNotionalScope::is_order")]
        min_notional_scope: MinNotionalScope,
    },
}

/// Which quantity the minimum notional is compared with under volume-capped execution.
///
/// `Order` (the default and the only behavior before this setting existed) checks the
/// order's notional, or a carried buy's remaining notional, before liquidity allocation;
/// the volume cap can then make the executed fill smaller than the minimum. `Fill`
/// additionally requires every executed fill, fresh or carried, to be worth at least the
/// minimum at its execution price before fees.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MinNotionalScope {
    #[default]
    Order,
    Fill,
}

impl MinNotionalScope {
    pub fn is_order(&self) -> bool {
        *self == Self::Order
    }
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
            ..
        } = self
        {
            ensure!(
                matches!(version, 1..=3),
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
        models::build(self, fee, slippage, allocation, initial_cash, first_day)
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

    #[cfg(test)]
    fn reference_pending(&self) -> Option<(&'static str, i64, f64, u32)> {
        None
    }

    /// Remaining DipDCA reserve, zero when no allocation is configured.
    fn reserve(&self) -> f64;
}

#[cfg(test)]
mod tests;
