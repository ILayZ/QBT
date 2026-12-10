use crate::strategy_warnings;
use anyhow::{Result, ensure};
use qbt_engine::backtest::BacktestResult;
use qbt_engine::data::PriceSeries;
use qbt_engine::portfolio::{PortfolioResult, PortfolioSpec};
use serde::Serialize;
use serde_json::json;
use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::Path;

fn write_json(path: &Path, value: &impl Serialize) -> Result<()> {
    let mut writer = BufWriter::new(File::create(path)?);
    serde_json::to_writer(&mut writer, value)?;
    writer.flush()?;
    Ok(())
}

#[derive(Default, serde::Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct DatasetMetadata {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub symbol: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub quote_currency: Option<String>,
}

impl DatasetMetadata {
    pub fn is_empty(&self) -> bool {
        self.symbol.is_none() && self.quote_currency.is_none()
    }
}

pub fn summary(path: &Path, results: &[BacktestResult]) -> Result<()> {
    summary_with_metadata(path, results, &DatasetMetadata::default())
}

pub fn summary_with_metadata(
    path: &Path,
    results: &[BacktestResult],
    metadata: &DatasetMetadata,
) -> Result<()> {
    let baseline = results
        .iter()
        .find(|result| result.strategy_name == "DCA")
        .or_else(|| results.first());
    let difference_key = baseline.map(|result| {
        if result.strategy_name == "DCA" {
            "difference_vs_dca".to_owned()
        } else {
            format!("difference_vs_{}", result.strategy_name.to_lowercase())
        }
    });
    let portfolios: Vec<_> = results
        .iter()
        .map(|r| {
            let mut portfolio = summary_fields(r);
            if let (Some(key), Some(baseline)) = (&difference_key, baseline) {
                portfolio[key] = json!(r.final_value - baseline.final_value);
            }
            portfolio
        })
        .collect();
    let mut report = json!({"version": 1, "portfolios": portfolios});
    if let Some(symbol) = &metadata.symbol {
        report["symbol"] = json!(symbol);
    }
    if let Some(quote_currency) = &metadata.quote_currency {
        report["quote_currency"] = json!(quote_currency);
    }
    write_json(path, &report)
}

fn summary_fields(r: &BacktestResult) -> serde_json::Value {
    let mut portfolio = json!({
        "name": r.strategy_name,
        "initial_capital": r.initial_capital,
        "final_equity": r.final_value,
        "total_return": r.total_return,
        "max_drawdown": r.max_drawdown,
        "sharpe_ratio": r.sharpe_ratio,
        "sortino_ratio": r.sortino_ratio,
        "calmar_ratio": r.calmar_ratio,
        "win_rate": r.win_rate,
        "profit_factor": r.profit_factor,
        "completed_trades": r.num_trades,
        "executed_orders": r.executed_orders,
        "skipped_buys": r.skipped_buys,
        "below_minimum_buys": r.below_minimum_buys,
        "mean_asset_weight": r.mean_asset_weight,
        "unspent_reserve": r.dip_reserve,
        "max_reserve_wait_hours": r.dip_reserve.map(|_| r.max_reserve_wait_hours),
    });
    if let Some(metrics) = &r.cash_flow_metrics {
        portfolio["cash_flows"] = json!(metrics);
    }
    let warnings = strategy_warnings(r);
    if !warnings.is_empty() {
        portfolio["warnings"] = json!(warnings);
    }
    portfolio
}

pub fn portfolio_summary(
    path: &Path,
    result: &PortfolioResult,
    quote_currency: Option<&str>,
) -> Result<()> {
    let mut summary = json!({
        "version": 1,
        "kind": "portfolio",
        "quote_currency": quote_currency,
        // Additive field: budget.daily_limit applies to each leg, not the whole account.
        "daily_buy_limit_scope": PortfolioSpec::DAILY_BUY_LIMIT_SCOPE,
        "portfolio": summary_fields(&result.result),
        "legs": result.legs,
    });
    if let Some(calendar) = &result.calendar_metrics {
        summary["metrics_version"] = json!(PortfolioSpec::CALENDAR_METRICS_VERSION);
        summary["portfolio"]["cagr"] = json!(calendar.cagr);
        summary["valuation_calendar"] = json!({
            "elapsed_seconds": calendar.elapsed_seconds,
            "interval_seconds": calendar.interval_seconds,
            "complete_regular_grid": calendar.complete_regular_grid,
            "annualization_days": calendar.annualization_days,
        });
        if let Some(reason) = calendar.cagr_unavailable_reason {
            summary["valuation_calendar"]["cagr_unavailable_reason"] = json!(reason);
        }
    }
    write_json(path, &summary)
}

pub fn portfolio_equity(path: &Path, result: &PortfolioResult) -> Result<()> {
    ensure!(
        result.timestamps.len() == result.result.equity_curve.len(),
        "Equity length mismatch"
    );
    write_json(
        path,
        &json!({
            "version": 1,
            "timestamps": result.timestamps,
            "equity": result.result.equity_curve,
        }),
    )
}

pub fn equity(path: &Path, series: &PriceSeries, results: &[BacktestResult]) -> Result<()> {
    #[derive(Serialize)]
    struct Curve<'a> {
        name: &'a str,
        values: &'a [f64],
    }

    #[derive(Serialize)]
    struct Equity<'a> {
        version: u32,
        timestamps: Vec<chrono::DateTime<chrono::Utc>>,
        portfolios: Vec<Curve<'a>>,
    }

    let mut portfolios = Vec::with_capacity(results.len());
    for result in results {
        ensure!(
            result.equity_curve.len() == series.len(),
            "Equity length mismatch"
        );
        portfolios.push(Curve {
            name: &result.strategy_name,
            values: &result.equity_curve,
        });
    }
    let equity = Equity {
        version: 1,
        timestamps: series.bars.iter().map(|bar| bar.timestamp).collect(),
        portfolios,
    };
    write_json(path, &equity)
}
