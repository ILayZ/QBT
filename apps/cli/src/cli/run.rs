use super::options::{SimulationOptions, parse_execution};
use super::report::{ReportPaths, render, series_symbol};
use crate::manifest::{RunManifest, distinct_paths};
use anyhow::Result;
use argh::FromArgs;
use qbt_engine::backtest::{BacktestConfig, BuyBudget, CashFlow, ExecutionPolicy, TwrMethod};
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::run::BUILTINS;
use qbt_engine::strategy::catalog::{
    COMPARISON_ID, DEFAULT_DCA_AMOUNT, DEFAULT_DCA_INTERVAL, DEFAULT_DIP_LOOKBACK,
    DEFAULT_DIP_PERCENT, DEFAULT_STRATEGY,
};
use qbt_report::json::DatasetMetadata;
use std::path::{Path, PathBuf};

/// Run a backtest on a price series
#[derive(FromArgs)]
#[argh(subcommand, name = "run")]
pub struct RunArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// external deposits and withdrawals CSV (timestamp,amount)
    #[argh(option)]
    pub cash_flows: Option<PathBuf>,
    /// cash-flow return method: legacy-v1 (default) or open-linked-v2
    #[argh(option, default = "TwrMethod::default()")]
    pub twr_method: TwrMethod,
    /// bar timeframe (1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option, default = "Timeframe::default()")]
    pub timeframe: Timeframe,
    /// market symbol to record in the results
    #[argh(option)]
    pub symbol: Option<String>,
    /// quote currency to record in the results
    #[argh(option)]
    pub quote_currency: Option<String>,
    /// output report path
    #[argh(option, default = r#"std::path::PathBuf::from("report.html")"#)]
    pub output: PathBuf,
    /// save a reproducible JSON run manifest
    #[argh(option)]
    pub save_manifest: Option<PathBuf>,
    /// write the resolved manifest without running the simulation (requires --save-manifest)
    #[argh(switch)]
    pub manifest_only: bool,
    /// trailing lookback for DipDCA in hours
    #[argh(option, default = "DEFAULT_DIP_LOOKBACK")]
    pub dip_lookback: usize,
    /// percent below trailing high required by DipDCA
    #[argh(option, default = "DEFAULT_DIP_PERCENT")]
    pub dip_percent: f64,
    /// built-in strategy name or @path to a user rule JSON file
    #[argh(option, default = "DEFAULT_STRATEGY.to_string()")]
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
    /// minimum order value before fees, buys and sells; volume-capped fills may be smaller unless the execution sets "min_notional_scope":"fill"
    #[argh(option)]
    pub min_notional: Option<f64>,
    /// count buy fees towards the daily limit
    #[argh(switch)]
    pub limit_includes_fees: bool,
    /// write fills and rejected orders to this CSV
    #[argh(option)]
    pub ledger: Option<PathBuf>,
    /// portfolio summary JSON path
    #[argh(option)]
    pub summary: Option<PathBuf>,
    /// per-bar equity JSON path
    #[argh(option)]
    pub equity: Option<PathBuf>,
    /// write a versioned JSON input for qbt report
    #[argh(option)]
    pub report_data: Option<PathBuf>,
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

impl RunArgs {
    pub fn execute(&self) -> Result<()> {
        let name = self.strategy.as_str();
        let include_benchmarks = name.eq_ignore_ascii_case(COMPARISON_ID);
        let names = if include_benchmarks {
            BUILTINS.as_slice()
        } else {
            std::slice::from_ref(&name)
        };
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
                twr_method: self.twr_method,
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
        .resolve(names, include_benchmarks)?;
        anyhow::ensure!(
            self.twr_method.is_legacy() || !spec.config.cash_flows.is_empty(),
            "--twr-method open-linked-v2 requires a non-empty --cash-flows file"
        );
        let dataset_metadata = DatasetMetadata {
            symbol: self.symbol.clone(),
            quote_currency: self.quote_currency.clone(),
        };
        let series = PriceSeries::from_path_with(
            &self.input,
            series_symbol(&dataset_metadata),
            spec.config.timeframe,
        )?;
        distinct_paths(&[
            self.strategy.strip_prefix('@').map(Path::new),
            Some(&self.input),
            self.cash_flows.as_deref(),
            Some(&self.output),
            self.ledger.as_deref(),
            self.save_manifest.as_deref(),
            self.summary.as_deref(),
            self.equity.as_deref(),
            self.report_data.as_deref(),
        ])?;
        anyhow::ensure!(
            !self.manifest_only || self.save_manifest.is_some(),
            "--manifest-only requires --save-manifest"
        );
        anyhow::ensure!(
            !self.manifest_only || self.report_data.is_none(),
            "--report-data requires a simulation. Omit --manifest-only to save report data"
        );
        let paths = ReportPaths {
            html: &self.output,
            ledger: self.ledger.as_deref(),
            summary: self.summary.as_deref(),
            equity: self.equity.as_deref(),
            report_data: self.report_data.as_deref(),
        };
        if let Some(path) = &self.save_manifest {
            anyhow::ensure!(!path.try_exists()?, "Choose a new manifest path");
            let manifest = RunManifest::new(&series, spec, dataset_metadata)?;
            if self.manifest_only {
                return manifest.save(path);
            }
            render(&manifest.spec, &series, &manifest.dataset_metadata, &paths)?;
            manifest.save(path)?;
        } else {
            render(&spec, &series, &dataset_metadata, &paths)?;
        }
        Ok(())
    }
}
