use super::ExecutionPolicy;
use crate::data::{PriceSeries, Timeframe};
use crate::metrics::ProfitFactor;
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use std::path::Path;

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

/// Version of the cash-flow-adjusted return methodology.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum TwrMethod {
    /// Historical close-to-close approximation, preserved for replay.
    #[default]
    LegacyV1,
    /// Link the return before and after the opening cash flow.
    OpenLinkedV2,
}

impl TwrMethod {
    pub fn is_legacy(&self) -> bool {
        *self == Self::LegacyV1
    }

    pub fn id(self) -> &'static str {
        match self {
            Self::LegacyV1 => "legacy-v1",
            Self::OpenLinkedV2 => "open-linked-v2",
        }
    }
}

impl std::str::FromStr for TwrMethod {
    type Err = anyhow::Error;
    fn from_str(value: &str) -> Result<Self> {
        match value {
            "legacy-v1" => Ok(Self::LegacyV1),
            "open-linked-v2" => Ok(Self::OpenLinkedV2),
            _ => anyhow::bail!("TWR method must be legacy-v1 or open-linked-v2"),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CashFlowMetrics {
    pub deposits: f64,
    pub withdrawals: f64,
    pub net_flow: f64,
    pub twr: f64,
    #[serde(default, skip_serializing_if = "TwrMethod::is_legacy")]
    pub twr_method: TwrMethod,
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
    #[serde(default, skip_serializing_if = "TwrMethod::is_legacy")]
    pub twr_method: TwrMethod,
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
            twr_method: TwrMethod::LegacyV1,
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
