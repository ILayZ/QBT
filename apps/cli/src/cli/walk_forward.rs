use super::options::{SimulationOptions, parse_execution};
use crate::manifest::{RunManifest, distinct_paths};
use crate::progress::ProgressFile;
use anyhow::{Context, Result};
use argh::FromArgs;
use qbt_engine::backtest::{
    BacktestConfig, Backtester, BuyBudget, CashFlow, ExecutionPolicy, TwrMethod, WalkForwardConfig,
};
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::run::RunSpec;
use qbt_engine::search::SearchSpec;
use qbt_engine::strategy::catalog::{
    DEFAULT_DCA_AMOUNT, DEFAULT_DCA_INTERVAL, DEFAULT_DIP_LOOKBACK, DEFAULT_DIP_PERCENT,
    STRATEGIES, parse_parameter_value_for,
};
use qbt_report::json::DatasetMetadata;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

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
    /// cash-flow return method: legacy-v1 (default) or open-linked-v2
    #[argh(option, default = "TwrMethod::default()")]
    pub twr_method: TwrMethod,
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
    /// minimum order value before fees, buys and sells; volume-capped fills may be smaller unless the execution sets "min_notional_scope":"fill"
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
        .resolve(&[&self.strategy], false)?;
        anyhow::ensure!(
            self.twr_method.is_legacy() || !spec.config.cash_flows.is_empty(),
            "--twr-method open-linked-v2 requires a non-empty --cash-flows file"
        );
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

pub(super) fn render_windows(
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
