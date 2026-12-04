pub(crate) mod lookahead;
mod paper;
mod portfolio;
mod stress;

use anyhow::{Context, Result};
use argh::FromArgs;
use qbt_engine::backtest::{
    BacktestConfig, Backtester, BuyBudget, CashFlow, ExecutionPolicy, WalkForwardConfig,
};
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::run::{BUILTINS, RunSpec, builtin_strategy_for};
use qbt_engine::search::{MAX_WORKERS, SearchDataset, SearchOutput, SearchSpec, run_trials};
use qbt_engine::strategy::catalog::{
    COMPARISON_ID, DEFAULT_DCA_AMOUNT, DEFAULT_DCA_INTERVAL, DEFAULT_DIP_LOOKBACK,
    DEFAULT_DIP_PERCENT, DEFAULT_STRATEGY, STRATEGIES, parse_parameter_value_for, strategy_catalog,
};
use qbt_engine::strategy::{BarRule, Strategy, dsl};
use qbt_report::json::DatasetMetadata;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};

use crate::manifest::{RunManifest, bars_hash, distinct_paths, executable_hash};
use crate::progress::ProgressFile;
use crate::saved_report;

/// QBT - High-performance quantitative backtesting engine
#[derive(FromArgs)]
pub struct Cli {
    /// subcommand
    #[argh(subcommand)]
    pub command: Command,
}

#[derive(FromArgs)]
#[argh(subcommand)]
pub enum Command {
    /// Run a backtest on a price series
    Run(RunArgs),
    /// Run or resume a paper session on a recorded feed
    Paper(paper::PaperArgs),
    /// Check a strategy for decisions that depend on unseen bars
    CheckLookahead(lookahead::LookaheadArgs),
    /// Backtest multiple symbols on one shared cash account
    Portfolio(portfolio::PortfolioArgs),
    /// Validate and describe an OHLCV dataset
    InspectDataset(InspectDatasetArgs),
    /// Validate a legacy bar rule or rule document
    ValidateRule(ValidateRuleArgs),
    /// Replay a saved run
    Replay(ReplayArgs),
    /// Evaluate fixed parameters across independent time windows
    WalkForward(WalkForwardArgs),
    /// Search parameter combinations for a built-in strategy
    Search(SearchArgs),
    /// Render a heatmap of saved parameter search results
    SearchReport(SearchReportArgs),
    /// Simulate cost shocks and seeded historical resamples
    Stress(stress::StressArgs),
    /// Generate HTML report
    Report(ReportArgs),
    /// List available strategies
    Strategies(StrategiesArgs),
}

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
    /// minimum executed order value before fees (buys and sells)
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

/// Print JSON metadata for a valid OHLCV dataset
#[derive(FromArgs)]
#[argh(subcommand, name = "inspect-dataset")]
pub struct InspectDatasetArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// bar timeframe (auto, 1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option, default = r#""1h".to_owned()"#)]
    pub timeframe: String,
}

/// Print validation results for a legacy bar rule or qbt.rule document
#[derive(FromArgs)]
#[argh(subcommand, name = "validate-rule")]
pub struct ValidateRuleArgs {
    /// rule JSON file
    #[argh(option)]
    pub input: PathBuf,
}

impl ValidateRuleArgs {
    pub fn execute(&self) -> Result<()> {
        let text = std::fs::read_to_string(&self.input)
            .with_context(|| format!("Open rule {}", self.input.display()))?;
        let (valid, errors, warm_up) = match serde_json::from_str::<Value>(&text) {
            Err(error) => (
                false,
                vec![json!({"path": "", "message": error.to_string()})],
                Value::Null,
            ),
            Ok(value) if value.get("schema").is_some() => match dsl::parse(&text) {
                Ok(document) => (true, Vec::new(), json!(document.warm_up())),
                Err(errors) => (
                    false,
                    errors
                        .into_iter()
                        .map(|error| json!({"path": error.path, "message": error.message}))
                        .collect(),
                    Value::Null,
                ),
            },
            Ok(_) => match serde_json::from_str::<BarRule>(&text) {
                Ok(rule) => match rule.validate() {
                    Ok(()) => (true, Vec::new(), Value::Null),
                    Err(error) => (
                        false,
                        vec![json!({"path": "", "message": error.to_string()})],
                        Value::Null,
                    ),
                },
                Err(error) => (
                    false,
                    vec![json!({"path": "", "message": error.to_string()})],
                    Value::Null,
                ),
            },
        };
        println!(
            "{}",
            json!({"valid": valid, "errors": errors, "warm_up": warm_up})
        );
        if !valid {
            std::process::exit(1);
        }
        Ok(())
    }
}

impl InspectDatasetArgs {
    pub fn execute(&self) -> Result<()> {
        let symbol = "DATA".to_owned();
        let (series, timeframe) = if self.timeframe == "auto" {
            let series = PriceSeries::from_path_unvalidated(&self.input, symbol)?;
            let timeframe = Timeframe::detect(&series)?;
            series.validate_with(timeframe)?;
            (series, timeframe)
        } else {
            let timeframe = self.timeframe.parse()?;
            (
                PriceSeries::from_path_with(&self.input, symbol, timeframe)?,
                timeframe,
            )
        };
        println!(
            "{}",
            serde_json::json!({
                "schema_version": 1,
                "timeframe": timeframe,
                "row_count": series.len(),
                "start": series.bars[0].timestamp,
                "end": series.bars[series.len() - 1].timestamp,
            })
        );
        Ok(())
    }
}

/// Replay a saved run against its original dataset
#[derive(FromArgs)]
#[argh(subcommand, name = "replay")]
pub struct ReplayArgs {
    /// saved JSON run manifest
    #[argh(option)]
    pub manifest: PathBuf,
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// output report path
    #[argh(option, default = r#"PathBuf::from("report.html")"#)]
    pub output: PathBuf,
    /// optional order ledger CSV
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
}

/// Evaluate fixed parameters across independent time windows
#[derive(FromArgs)]
#[argh(subcommand, name = "walk-forward")]
pub struct WalkForwardArgs {
    /// input CSV or Parquet file
    #[argh(option)]
    pub input: PathBuf,
    /// external deposits and withdrawals CSV (timestamp,amount)
    #[argh(option)]
    pub cash_flows: Option<PathBuf>,
    /// bar timeframe (1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option, default = "Timeframe::default()")]
    pub timeframe: Timeframe,
    /// quote currency to record in the results
    #[argh(option)]
    pub quote_currency: Option<String>,
    /// trailing lookback for DipDCA in hours
    #[argh(option)]
    pub dip_lookback: Option<usize>,
    /// percent below trailing high required by DipDCA
    #[argh(option)]
    pub dip_percent: Option<f64>,
    /// built-in strategy name or @path to a user rule JSON file
    #[argh(option, default = r#""MomentumSMA".to_string()"#)]
    pub strategy: String,
    /// DCA interval in hours
    #[argh(option)]
    pub dca_interval: Option<u32>,
    /// DCA amount
    #[argh(option)]
    pub dca_amount: Option<f64>,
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
    /// initial capital per test window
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
    /// history offset in 30-day months
    #[argh(option, default = r#"12"#)]
    pub train: u32,
    /// test months
    #[argh(option, default = r#"6"#)]
    pub test: u32,
    /// step months
    #[argh(option, default = r#"6"#)]
    pub step: u32,
    /// write resolved simulation settings, metrics and UTC bar boundaries as JSON
    #[argh(option)]
    pub summary: Option<PathBuf>,
    /// train-only parameter search specification (built-in strategies only)
    #[argh(option)]
    pub optimize: Option<PathBuf>,
    /// save a reproducible windowed run manifest
    #[argh(option)]
    pub save_manifest: Option<PathBuf>,
    /// output path
    #[argh(
        option,
        default = r#"std::path::PathBuf::from("walk_forward_report.html")"#
    )]
    pub output: PathBuf,
}

/// Search parameter combinations on one price series
#[derive(FromArgs)]
#[argh(subcommand, name = "search")]
pub struct SearchArgs {
    /// input CSV or Parquet file
    #[argh(option)]
    pub input: PathBuf,
    /// JSON search specification
    #[argh(option)]
    pub spec: PathBuf,
    /// output JSON result path (must not already exist)
    #[argh(option)]
    pub output: Option<PathBuf>,
    /// print validated resolved JSON without creating output
    #[argh(switch)]
    pub validate_only: bool,
    /// bound the search space while validating for a hosted run
    #[argh(option)]
    pub max_candidates: Option<usize>,
    /// number of parallel workers
    #[argh(option, default = "default_workers()")]
    pub workers: usize,
}

/// Render a heatmap of saved parameter search results
#[derive(FromArgs)]
#[argh(subcommand, name = "search-report")]
pub struct SearchReportArgs {
    /// input JSON result from qbt search
    #[argh(option)]
    pub input: PathBuf,
    /// output HTML path
    #[argh(option)]
    pub output: PathBuf,
    /// parameter on the horizontal axis (defaults to the first dimension)
    #[argh(option)]
    pub x: Option<String>,
    /// parameter on the vertical axis (defaults to the second dimension)
    #[argh(option)]
    pub y: Option<String>,
    /// fix a non-axis dimension to a domain value using id=value (repeatable)
    #[argh(option)]
    pub fix: Vec<String>,
}

fn default_workers() -> usize {
    std::thread::available_parallelism()
        .map(|workers| workers.get())
        .unwrap_or(1)
}

/// Generate HTML from report data saved by run or replay
#[derive(FromArgs)]
#[argh(subcommand, name = "report")]
pub struct ReportArgs {
    /// input JSON file created by run or replay with --report-data
    #[argh(option)]
    pub input: PathBuf,
    /// output HTML path
    #[argh(option, default = r#"std::path::PathBuf::from("report.html")"#)]
    pub output: PathBuf,
}

/// List available strategies
#[derive(FromArgs)]
#[argh(subcommand, name = "strategies")]
pub struct StrategiesArgs {
    /// show detailed strategy parameters
    #[argh(switch)]
    pub verbose: bool,
    /// print the machine-readable strategy catalog
    #[argh(switch)]
    pub json: bool,
}

fn parse_execution(raw: &str) -> Result<ExecutionPolicy, String> {
    let policy: ExecutionPolicy =
        serde_json::from_str(raw).map_err(|e| format!("Invalid execution JSON: {e}"))?;
    policy.validate().map_err(|e| e.to_string())?;
    Ok(policy)
}

struct SimulationOptions {
    dca_interval: u32,
    dca_amount: f64,
    dip_lookback: usize,
    dip_percent: f64,
    parameters: Vec<String>,
    config: BacktestConfig,
    budget: BuyBudget,
}

impl SimulationOptions {
    fn resolve(self, names: &[&str], include_benchmarks: bool) -> Result<RunSpec> {
        // CF-017: Validate positive intervals and parameters at CLI boundary
        if self.dca_interval == 0 {
            anyhow::bail!("DCA interval must be positive, got 0");
        }
        let capital = self.config.initial_capital;
        if !capital.is_finite() || capital <= 0.0 {
            anyhow::bail!("Initial capital must be positive, got {capital}");
        }
        let fee = self.config.trading_fee;
        if !(0.0..1.0).contains(&fee) {
            anyhow::bail!("Trading fee must be in [0, 1), got {fee}");
        }
        let slippage = self.config.slippage;
        if !(0.0..1.0).contains(&slippage) {
            anyhow::bail!("Slippage must be in [0, 1), got {slippage}");
        }
        anyhow::ensure!(
            self.config.risk_free_rate.is_finite(),
            "Risk-free rate must be finite"
        );

        let mut parameters = HashMap::from([
            (
                "dca_interval".to_owned(),
                serde_json::json!(self.dca_interval),
            ),
            ("dca_amount".to_owned(), serde_json::json!(self.dca_amount)),
            (
                "dip_lookback".to_owned(),
                serde_json::json!(self.dip_lookback),
            ),
            (
                "dip_percent".to_owned(),
                serde_json::json!(self.dip_percent),
            ),
        ]);
        if let Some(amount) = self.budget.entry_amount {
            parameters.insert("order_amount".to_owned(), serde_json::json!(amount));
        }
        for raw in &self.parameters {
            let (id, value) = raw
                .split_once('=')
                .ok_or_else(|| anyhow::anyhow!("--param expects key=value, got '{raw}'"))?;
            anyhow::ensure!(!id.is_empty(), "--param expects a non-empty key");
            anyhow::ensure!(
                !parameters.contains_key(&format!("__explicit_{id}")),
                "Duplicate --param '{id}'"
            );
            let value = parse_parameter_value_for(id, value, self.config.timeframe)?;
            parameters.insert(format!("__explicit_{id}"), Value::Null);
            parameters.insert(id.to_owned(), value);
        }
        if names.len() > 1 {
            for raw in &self.parameters {
                let id = raw.split_once('=').map(|(id, _)| id).unwrap_or(raw);
                anyhow::ensure!(
                    STRATEGIES
                        .iter()
                        .any(|definition| definition.supports_parameter(id)),
                    "No compared strategy declares parameter '{id}'"
                );
            }
        }
        let amount = parameters
            .get("order_amount")
            .and_then(Value::as_f64)
            .unwrap_or(self.dca_amount);
        anyhow::ensure!(
            amount.is_finite() && amount > 0.0,
            "Order amount must be positive and finite"
        );
        let budget = BuyBudget {
            entry_amount: parameters.get("order_amount").and_then(Value::as_f64),
            ..self.budget
        };
        let strategies = names
            .iter()
            .map(|name| {
                if let Some(path) = name.strip_prefix('@') {
                    anyhow::ensure!(
                        self.parameters.is_empty(),
                        "User rules do not accept --param overrides"
                    );
                    anyhow::ensure!(
                        self.budget.entry_amount.is_none(),
                        "Set amount in the rule definition"
                    );
                    let json = std::fs::read_to_string(path)
                        .with_context(|| format!("Open rule {path}"))?;
                    let value: Value =
                        serde_json::from_str(&json).context("Invalid bar rule JSON")?;
                    if value.get("schema").is_some() {
                        return Ok(Strategy::Rule(
                            dsl::parse(&json).map_err(dsl::format_errors)?,
                        ));
                    }
                    let rule: BarRule =
                        serde_json::from_str(&json).context("Invalid bar rule JSON")?;
                    rule.validate()?;
                    return Ok(Strategy::BarRuleV1(rule));
                }
                let strategy_parameters = parameters
                    .iter()
                    .filter(|(id, _)| {
                        !id.starts_with("__explicit_")
                            && (STRATEGIES
                                .iter()
                                .find(|definition| {
                                    definition.id.eq_ignore_ascii_case(name)
                                        || definition
                                            .aliases
                                            .iter()
                                            .any(|alias| alias.eq_ignore_ascii_case(name))
                                })
                                .is_some_and(|definition| definition.supports_parameter(id))
                                || (names.len() == 1
                                    && self.parameters.iter().any(|raw| {
                                        raw.split_once('=')
                                            .is_some_and(|(key, _)| key == id.as_str())
                                    })))
                    })
                    .map(|(id, value)| (id.clone(), value.clone()))
                    .collect();
                builtin_strategy_for(name, &strategy_parameters, self.config.timeframe)
            })
            .collect::<Result<Vec<_>>>()?;
        let spec = RunSpec {
            version: RunSpec::VERSION,
            strategies,
            config: self.config,
            budget,
            include_benchmarks,
        };
        spec.validate()?;
        Ok(spec)
    }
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

impl ReplayArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[
            Some(&self.input),
            Some(&self.output),
            self.ledger.as_deref(),
            Some(&self.manifest),
            self.summary.as_deref(),
            self.equity.as_deref(),
            self.report_data.as_deref(),
        ])?;
        let manifest = RunManifest::load(&self.manifest)?;
        let series = PriceSeries::from_path_with(
            &self.input,
            series_symbol(&manifest.dataset_metadata),
            manifest.spec.config.timeframe,
        )?;
        manifest.verify(&series)?;
        manifest.spec.validate()?;
        anyhow::ensure!(
            manifest.optimize.is_none() || manifest.windows.is_some(),
            "Optimized manifests require walk-forward windows"
        );
        if let Some(windows) = &manifest.windows {
            anyhow::ensure!(
                self.ledger.is_none() && self.equity.is_none() && self.report_data.is_none(),
                "Windowed runs support HTML and summary outputs"
            );
            return render_windows(
                &manifest.spec,
                &series,
                windows,
                manifest.optimize.as_ref(),
                manifest.dataset_metadata.quote_currency.as_deref(),
                &self.output,
                self.summary.as_deref(),
            );
        }
        render(
            &manifest.spec,
            &series,
            &manifest.dataset_metadata,
            &ReportPaths {
                html: &self.output,
                ledger: self.ledger.as_deref(),
                summary: self.summary.as_deref(),
                equity: self.equity.as_deref(),
                report_data: self.report_data.as_deref(),
            },
        )
    }
}

fn series_symbol(metadata: &DatasetMetadata) -> String {
    metadata.symbol.clone().unwrap_or_else(|| "DATA".to_owned())
}

struct ReportPaths<'a> {
    html: &'a Path,
    ledger: Option<&'a Path>,
    summary: Option<&'a Path>,
    equity: Option<&'a Path>,
    report_data: Option<&'a Path>,
}

const ORDER_HEADER: &str =
    "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash";

fn write_order_event(
    mut writer: impl std::io::Write,
    name: &str,
    e: &qbt_engine::backtest::OrderEvent,
) -> std::io::Result<()> {
    writeln!(
        writer,
        "{},{},{},{},{},{},{},{},{}",
        name,
        e.signal_time.to_rfc3339(),
        e.execution_time.to_rfc3339(),
        e.side,
        e.status,
        e.price,
        e.quantity,
        e.fee,
        e.cash
    )
}

fn render(
    spec: &RunSpec,
    series: &PriceSeries,
    metadata: &DatasetMetadata,
    paths: &ReportPaths<'_>,
) -> Result<()> {
    use qbt_report::ReportData;
    use std::io::{BufWriter, Write};

    let mut progress = ProgressFile::from_environment();
    let mut ledger = paths
        .ledger
        .map(std::fs::File::create)
        .transpose()?
        .map(BufWriter::new);
    if let Some(w) = &mut ledger {
        writeln!(w, "{ORDER_HEADER}")?;
    }
    let results = spec.execute_with_progress(
        series,
        |name, e| {
            if let Some(w) = &mut ledger {
                write_order_event(w, name, &e)?;
            }
            Ok(())
        },
        |event| progress.simulation(event),
    )?;
    for result in &results {
        for warning in qbt_report::strategy_warnings(result) {
            eprintln!("warning: {}: {warning}", result.strategy_name);
        }
    }
    progress.rendering();
    if let Some(w) = &mut ledger {
        w.flush()?;
    }
    if let Some(path) = paths.summary {
        qbt_report::json::summary_with_metadata(path, &results, metadata)?;
    }
    if let Some(path) = paths.equity {
        qbt_report::json::equity(path, series, &results)?;
    }
    let report = ReportData::with_currency(
        &results,
        spec.include_benchmarks,
        metadata.quote_currency.as_deref(),
    )?;
    report.write_html(paths.html)?;
    if let Some(path) = paths.report_data {
        saved_report::save(path, &report)?;
    }

    println!("Report written to {}", paths.html.display());
    Ok(())
}

impl WalkForwardArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[
            self.strategy.strip_prefix('@').map(Path::new),
            Some(&self.input),
            self.cash_flows.as_deref(),
            Some(&self.output),
            self.summary.as_deref(),
            self.optimize.as_deref(),
            self.save_manifest.as_deref(),
        ])?;

        // CF-017: Validate positive window sizes at CLI boundary
        if self.train == 0 {
            anyhow::bail!("Train months must be positive, got 0");
        }
        if self.test == 0 {
            anyhow::bail!("Test months must be positive, got 0");
        }
        if self.step == 0 {
            anyhow::bail!("Step months must be positive, got 0");
        }

        anyhow::ensure!(
            self.optimize.is_none() || !self.strategy.starts_with('@'),
            "--optimize requires a built-in --strategy, not @rule"
        );
        if let Some(path) = &self.save_manifest {
            anyhow::ensure!(!path.try_exists()?, "Choose a new manifest path");
        }
        let spec = SimulationOptions {
            dca_interval: self.dca_interval.unwrap_or(DEFAULT_DCA_INTERVAL),
            dca_amount: self.dca_amount.unwrap_or(DEFAULT_DCA_AMOUNT),
            dip_lookback: self.dip_lookback.unwrap_or(DEFAULT_DIP_LOOKBACK),
            dip_percent: self.dip_percent.unwrap_or(DEFAULT_DIP_PERCENT),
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
        .resolve(&[&self.strategy], false)?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".to_owned(), spec.config.timeframe)?;

        let wf_config = WalkForwardConfig {
            train_months: self.train,
            test_months: self.test,
            step_months: self.step,
        };

        let optimize = self
            .optimize
            .as_deref()
            .map(|path| self.load_optimization(path, &spec))
            .transpose()?;

        render_windows(
            &spec,
            &series,
            &wf_config,
            optimize.as_ref(),
            self.quote_currency.as_deref(),
            &self.output,
            self.summary.as_deref(),
        )?;
        if let Some(path) = &self.save_manifest {
            let metadata = DatasetMetadata {
                symbol: None,
                quote_currency: self.quote_currency.clone(),
            };
            let mut manifest = RunManifest::new(&series, spec, metadata)?;
            manifest.windows = Some(wf_config);
            manifest.optimize = optimize;
            manifest.save(path)?;
        }
        Ok(())
    }

    fn load_optimization(&self, path: &Path, spec: &RunSpec) -> Result<SearchSpec> {
        let value: Value = serde_json::from_reader(std::fs::File::open(path)?)?;
        anyhow::ensure!(
            value.get("config").is_none() && value.get("budget").is_none(),
            "Set capital, fees and budgets with walk-forward flags"
        );
        let mut search: SearchSpec = serde_json::from_value(value)?;
        anyhow::ensure!(
            same_builtin(&search.strategy, &self.strategy),
            "Search spec strategy must equal --strategy ({})",
            self.strategy
        );
        let definition = STRATEGIES
            .iter()
            .find(|definition| same_builtin(definition.id, &self.strategy))
            .context("Optimization requires a built-in strategy")?;
        let mut overrides = [
            ("dca_interval", self.dca_interval.map(Value::from)),
            ("dca_amount", self.dca_amount.map(Value::from)),
            ("dip_lookback", self.dip_lookback.map(Value::from)),
            ("dip_percent", self.dip_percent.map(Value::from)),
        ]
        .into_iter()
        .filter_map(|(id, value)| {
            value
                .filter(|_| definition.supports_parameter(id))
                .map(|value| (id, value))
        })
        .collect::<BTreeMap<_, _>>();
        for raw in &self.param {
            let (id, value) = raw.split_once('=').context("--param expects key=value")?;
            if id != "order_amount" {
                overrides.insert(id, parse_parameter_value_for(id, value, self.timeframe)?);
            }
        }
        for (id, value) in overrides {
            anyhow::ensure!(
                !search.space.iter().any(|domain| domain.id == id),
                "Walk-forward override '{id}' conflicts with a search dimension; remove one"
            );
            search.fixed.insert(id.to_owned(), value);
        }
        search.config = spec.config.clone();
        search.budget = spec.budget.clone();
        Ok(search)
    }
}

fn same_builtin(left: &str, right: &str) -> bool {
    STRATEGIES.iter().any(|definition| {
        let matches = |name| {
            definition.id.eq_ignore_ascii_case(name)
                || definition
                    .aliases
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(name))
        };
        matches(left) && matches(right)
    })
}

impl SearchArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.spec), self.output.as_deref()])?;
        anyhow::ensure!(
            (1..=MAX_WORKERS).contains(&self.workers),
            "workers must be between 1 and {MAX_WORKERS}"
        );
        let spec: SearchSpec = serde_json::from_reader(std::fs::File::open(&self.spec)?)?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".to_owned(), spec.config.timeframe)?;
        if self.validate_only {
            anyhow::ensure!(
                self.output.is_none(),
                "--validate-only does not write --output"
            );
            anyhow::ensure!(!series.bars.is_empty(), "Price series has no bars");
            spec.shape(self.max_candidates)?;
            if self.max_candidates.is_some() {
                anyhow::ensure!(
                    !spec.space.is_empty(),
                    "Parameter search requires at least one search dimension"
                );
                let slices = spec
                    .domain_values()?
                    .iter()
                    .skip(2)
                    .map(Vec::len)
                    .product::<usize>();
                anyhow::ensure!(
                    slices <= qbt_report::search::MAX_SLICES,
                    "Too many default heatmap slices ({slices}); narrow the search space"
                );
            }
            println!("{}", serde_json::to_string(&spec)?);
            return Ok(());
        }
        let output_path = self.output.as_ref().context("Search requires --output")?;
        anyhow::ensure!(
            self.max_candidates.is_none(),
            "--max-candidates requires --validate-only"
        );
        anyhow::ensure!(
            !output_path.try_exists()?,
            "Choose a new search output path"
        );
        use qbt_engine::run::{ProgressUnit, RunProgress};
        use std::sync::{
            Mutex,
            atomic::{AtomicUsize, Ordering},
        };
        let mut progress = ProgressFile::from_environment();
        let stats = if progress.enabled() {
            let (_, total) = spec.shape(None)?;
            progress.trial(RunProgress {
                unit: ProgressUnit::Trials,
                completed: 0,
                total,
            });
            Some((Mutex::new(progress), AtomicUsize::new(0), total))
        } else {
            None
        };
        let backtester = Backtester::new(spec.config.clone());
        let outcome = run_trials(&spec, self.workers, |strategy| {
            let result = backtester.run_with_budget(&series, strategy, &spec.budget, |_| Ok(()));
            if let Some((file, done, total)) = &stats {
                let mut file = file.lock().expect("search progress writer");
                let completed = done.fetch_add(1, Ordering::Relaxed) + 1;
                file.trial(RunProgress {
                    unit: ProgressUnit::Trials,
                    completed,
                    total: *total,
                });
            }
            result
        })?;
        let output = SearchOutput {
            version: 1,
            spec,
            dataset: SearchDataset {
                bars_xxh3_128: bars_hash(&series),
                rows: series.len(),
                start: series
                    .bars
                    .first()
                    .context("Price series has no bars")?
                    .timestamp,
                end: series
                    .bars
                    .last()
                    .context("Price series has no bars")?
                    .timestamp,
                quote_currency: None,
            },
            executable_xxh3_128: executable_hash()?,
            outcome,
        };
        let json = serde_json::to_vec_pretty(&serde_json::to_value(output)?)?;
        let mut file = std::fs::File::options()
            .write(true)
            .create_new(true)
            .open(output_path)
            .context("Choose a new search output path")?;
        use std::io::Write;
        file.write_all(&json)?;
        Ok(())
    }
}

impl SearchReportArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.output)])?;
        let output: SearchOutput = serde_json::from_reader(std::fs::File::open(&self.input)?)?;
        let x = self
            .x
            .as_deref()
            .or_else(|| output.spec.space.first().map(|domain| domain.id.as_str()))
            .context("Search report requires at least one search dimension")?;
        let y = self
            .y
            .as_deref()
            .or_else(|| output.spec.space.get(1).map(|domain| domain.id.as_str()));
        let fixed = self
            .fix
            .iter()
            .map(|raw| {
                let (id, value) = raw
                    .split_once('=')
                    .with_context(|| format!("--fix expects id=value, got '{raw}'"))?;
                let value = parse_parameter_value_for(id, value, Timeframe::default())?;
                Ok((id.to_owned(), value))
            })
            .collect::<Result<Vec<_>>>()?;
        let html = qbt_report::search::render_html(&output, x, y, &fixed)?;
        std::fs::write(&self.output, html)?;
        println!("Report written to {}", self.output.display());
        Ok(())
    }
}

fn render_windows(
    spec: &RunSpec,
    series: &PriceSeries,
    config: &WalkForwardConfig,
    optimize: Option<&SearchSpec>,
    quote_currency: Option<&str>,
    output: &Path,
    summary: Option<&Path>,
) -> Result<()> {
    let [strategy] = spec.strategies.as_slice() else {
        anyhow::bail!("Windowed runs require one strategy");
    };
    anyhow::ensure!(!spec.include_benchmarks, "Unexpected benchmarks");
    let mut progress = ProgressFile::from_environment();
    let (result, optimization) = if let Some(search) = optimize {
        anyhow::ensure!(
            same_builtin(&search.strategy, strategy.name()),
            "Optimized run strategy does not match the saved run"
        );
        anyhow::ensure!(
            serde_json::to_value(&search.config)? == serde_json::to_value(&spec.config)?
                && serde_json::to_value(&search.budget)? == serde_json::to_value(&spec.budget)?,
            "Optimized run config and budget do not match the saved run"
        );
        let optimized = Backtester::walk_forward_optimized(series, config, search, |event| {
            progress.simulation(event)
        })?;
        (optimized.result, Some(optimized.optimization))
    } else {
        let bt = Backtester::new(spec.config.clone());
        let fixed = bt.walk_forward_with_progress(
            series,
            |_, _| strategy.clone(),
            config,
            &spec.budget,
            |event| progress.simulation(event),
        )?;
        (fixed, None)
    };
    progress.rendering();

    let results = &result.out_of_sample_results;
    let report = if let Some(optimization) = &optimization {
        qbt_report::ReportData::optimized_walk_forward(&result, optimization, quote_currency)?
    } else {
        qbt_report::ReportData::walk_forward(&result, quote_currency)?
    };
    report.write_html(output)?;
    if let Some(path) = summary {
        use serde_json::json;
        let windows: Vec<_> = results
            .iter()
            .zip(&result.bounds)
            .enumerate()
            .map(|(index, (run, bounds))| {
                let mut window = json!({
                    "bounds": bounds, "strategy": run.strategy_name,
                    "initial_capital": run.initial_capital, "final_equity": run.final_value,
                    "total_return": run.total_return, "max_drawdown": run.max_drawdown,
                    "sharpe_ratio": run.sharpe_ratio, "sortino_ratio": run.sortino_ratio,
                    "calmar_ratio": run.calmar_ratio, "win_rate": run.win_rate,
                    "profit_factor": run.profit_factor, "completed_trades": run.num_trades,
                    "executed_orders": run.executed_orders
                });
                if let Some(metrics) = &run.cash_flow_metrics {
                    window["cash_flows"] = json!(metrics);
                }
                if let Some(optimization) = &optimization {
                    window["selected"] = json!(optimization[index].selected);
                    window["candidates"] = json!(optimization[index].candidates);
                }
                window
            })
            .collect();
        let mut data = json!({
            "version": 1, "config": config, "spec": spec, "windows": windows,
            "mean_return": result.total_oos_return, "positive_fraction": result.consistency
        });
        if let Some(search) = optimize {
            data["mode"] = json!("optimized");
            data["search"] = json!(search);
        }
        if let Some(quote_currency) = quote_currency {
            data["quote_currency"] = json!(quote_currency);
        }
        std::fs::write(path, serde_json::to_vec(&data)?)?;
    }
    println!(
        "Walk-forward complete: {} OOS periods, avg return {:.2}%, consistency {:.0}%",
        results.len(),
        result.total_oos_return * 100.0,
        result.consistency * 100.0
    );
    Ok(())
}

impl ReportArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.output)])?;
        saved_report::render(&self.input, &self.output)?;
        println!("Report written to {}", self.output.display());
        Ok(())
    }
}

impl StrategiesArgs {
    pub fn execute(&self) -> Result<()> {
        if self.json {
            println!("{}", serde_json::to_string_pretty(&strategy_catalog())?);
            return Ok(());
        }
        println!("• User rule - pass --strategy @path/to/rule.json (see README)");
        for strategy in &STRATEGIES {
            println!("• {} - {}", strategy.id, strategy.description);
            if self.verbose {
                if !strategy.aliases.is_empty() {
                    println!("    Aliases: {}", strategy.aliases.join(", "));
                }
                let flags = strategy
                    .parameter_ids
                    .iter()
                    .map(|id| format!("--{}", id.replace('_', "-")))
                    .collect::<Vec<_>>();
                println!("    Parameters: {}", flags.join(", "));
                for (id, value) in strategy.fixed_settings() {
                    println!("    {id} = {value} (fixed)");
                }
            }
        }
        Ok(())
    }
}
