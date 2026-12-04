use super::SimulationOptions;
use super::parse_execution;
use anyhow::{Result, ensure};
use argh::FromArgs;
use qbt_engine::backtest::{BacktestConfig, Backtester, BuyBudget, CashFlow, ExecutionPolicy};
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::diagnostics::check_strategy_lookahead;
use qbt_engine::strategy::catalog::{
    COMPARISON_ID, DEFAULT_DCA_AMOUNT, DEFAULT_DCA_INTERVAL, DEFAULT_DIP_LOOKBACK,
    DEFAULT_DIP_PERCENT,
};
use std::io::{self, Write};
use std::path::PathBuf;

/// Check for decisions that depend on unseen bars
#[derive(FromArgs)]
#[argh(subcommand, name = "check-lookahead")]
pub struct LookaheadArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// external deposits and withdrawals CSV (timestamp,amount)
    #[argh(option)]
    pub cash_flows: Option<PathBuf>,
    /// bar timeframe (1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option, default = "Timeframe::default()")]
    pub timeframe: Timeframe,
    /// trailing lookback for DipDCA in hours
    #[argh(option, default = "DEFAULT_DIP_LOOKBACK")]
    pub dip_lookback: usize,
    /// percent below trailing high required by DipDCA
    #[argh(option, default = "DEFAULT_DIP_PERCENT")]
    pub dip_percent: f64,
    /// built-in strategy name or @path to a user rule JSON file
    #[argh(option)]
    pub strategy: String,
    /// DCA interval in hours
    #[argh(option, default = "DEFAULT_DCA_INTERVAL")]
    pub dca_interval: u32,
    /// DCA amount
    #[argh(option, default = "DEFAULT_DCA_AMOUNT")]
    pub dca_amount: f64,
    /// order amount or daily DipDCA reserve allocation. VolAdjustedDCA divides this amount among the day's bars
    #[argh(option)]
    pub order_amount: Option<f64>,
    /// strategy parameter override in key=value form (repeatable)
    #[argh(option)]
    pub param: Vec<String>,
    /// maximum buy notional per strategy per UTC execution day
    #[argh(option)]
    pub daily_limit: Option<f64>,
    /// minimum executed order value before fees (buys and sells)
    #[argh(option)]
    pub min_notional: Option<f64>,
    /// count buy fees towards the daily limit
    #[argh(switch)]
    pub limit_includes_fees: bool,
    /// initial capital
    #[argh(option, default = "BacktestConfig::default().initial_capital")]
    pub capital: f64,
    /// trading fee
    #[argh(option, default = "BacktestConfig::default().trading_fee")]
    pub fee: f64,
    /// slippage
    #[argh(option, default = "BacktestConfig::default().slippage")]
    pub slippage: f64,
    /// execution model as JSON
    #[argh(
        option,
        from_str_fn(parse_execution),
        default = "ExecutionPolicy::default()"
    )]
    pub execution: ExecutionPolicy,
    /// risk-free rate (annual)
    #[argh(option, default = "BacktestConfig::default().risk_free_rate")]
    pub risk_free: f64,
}

impl LookaheadArgs {
    pub fn execute(&self) -> Result<bool> {
        let name = self.strategy.as_str();
        ensure!(
            !name.eq_ignore_ascii_case(COMPARISON_ID),
            "Select one strategy for check-lookahead"
        );
        let spec = SimulationOptions {
            dca_interval: self.dca_interval,
            dca_amount: self.dca_amount,
            dip_lookback: self.dip_lookback,
            dip_percent: self.dip_percent,
            parameters: self.param.clone(),
            config: BacktestConfig {
                initial_capital: self.capital,
                trading_fee: self.fee,
                slippage: self.slippage,
                risk_free_rate: self.risk_free,
                execution: self.execution.clone(),
                timeframe: self.timeframe,
                cash_flows: self
                    .cash_flows
                    .as_deref()
                    .map(CashFlow::from_csv)
                    .transpose()?
                    .unwrap_or_default(),
            },
            budget: BuyBudget {
                daily_limit: self.daily_limit,
                min_notional: self.min_notional,
                include_fees: self.limit_includes_fees,
                entry_amount: self.order_amount,
            },
        }
        .resolve(&[name], false)?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".into(), spec.config.timeframe)?;
        let result = check_strategy_lookahead(
            &Backtester::new(spec.config),
            &series,
            &spec.budget,
            &spec.strategies[0],
        )?;
        let mut stdout = io::stdout().lock();
        serde_json::to_writer(&mut stdout, &result)?;
        writeln!(stdout)?;
        stdout.flush()?;
        Ok(result.divergence.is_some())
    }
}
