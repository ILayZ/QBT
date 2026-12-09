pub mod json;
pub mod search;
pub mod stress;

use anyhow::Result;
use chrono::SecondsFormat;
use qbt_engine::backtest::{BacktestResult, WalkForwardResult};
use qbt_engine::metrics::ProfitFactor;
use qbt_engine::portfolio::{CagrUnavailableReason, LegSummary, PortfolioResult};
use std::path::Path;

use serde::{Deserialize, Serialize};

pub fn strategy_warnings(result: &BacktestResult) -> Vec<String> {
    if result.executed_orders == Some(0) && result.below_minimum_buys > 0 {
        vec!["no fills: every buy was below min_notional".to_owned()]
    } else {
        Vec::new()
    }
}

/// HTML report generator
pub struct HtmlReport;

impl HtmlReport {
    pub fn generate(results: &[BacktestResult], output_path: &Path) -> Result<()> {
        ReportData::new(results, false)?.write_html(output_path)
    }

    pub fn comparison(results: &[BacktestResult], output_path: &Path) -> Result<()> {
        ReportData::new(results, true)?.write_html(output_path)
    }
}

/// How a portfolio report describes `budget.daily_limit`: enforced per leg, cash shared.
pub const DAILY_BUY_LIMIT_SCOPE_LABEL: &str = "Per leg (legs share cash)";

/// Data needed to render the report without access to the simulation.
#[derive(Serialize, Deserialize)]
pub struct ReportData {
    portfolios: Vec<PortfolioReport>,
    comparison: Option<Vec<ComparisonPortfolio>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    comparison_baseline: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    quote_currency: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    single_equity: Option<Vec<f64>>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    equity_x_is_mark_index: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    window_summary: Option<WindowSummary>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    legs: Vec<LegReport>,
}

#[derive(Serialize, Deserialize)]
struct LegReport {
    symbol: String,
    strategy: String,
    final_quantity: f64,
    final_value: f64,
    executed_orders: usize,
    skipped_buys: usize,
}

#[derive(Serialize, Deserialize)]
struct WindowSummary {
    mean_return: f64,
    positive_fraction: f64,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    includes_external_flows: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    selected_parameters: Vec<String>,
}

#[derive(Serialize, Deserialize)]
struct PortfolioReport {
    name: String,
    rows: Vec<(String, String)>,
}

#[derive(Serialize, Deserialize)]
struct ComparisonPortfolio {
    name: String,
    final_equity: f64,
    difference_vs_dca: f64,
    max_drawdown: f64,
    mean_asset_weight: f64,
    skipped_buys: usize,
    below_minimum_buys: usize,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    warnings: Vec<String>,
    equity: Vec<f64>,
}

fn format_ratio(ratio: Option<f64>) -> String {
    ratio.map_or_else(|| "N/A".into(), |value| format!("{value:.2}"))
}

fn format_win_rate(rate: Option<f64>, num_trades: usize) -> String {
    if num_trades == 0 {
        return "N/A (no closed trades)".into();
    }
    rate.map_or_else(|| "N/A".into(), |value| format!("{:.1}%", value * 100.0))
}

fn format_profit_factor(factor: Option<ProfitFactor>, num_trades: usize) -> String {
    if num_trades == 0 {
        return "N/A (no closed trades)".into();
    }
    match factor {
        Some(ProfitFactor::Infinite) => "∞ (no realized losses)".into(),
        Some(ProfitFactor::Finite(value)) => format_ratio(Some(value)),
        None => "N/A".into(),
    }
}

impl ReportData {
    pub fn new(results: &[BacktestResult], comparison: bool) -> Result<Self> {
        Self::with_currency(results, comparison, None)
    }

    pub fn with_currency(
        results: &[BacktestResult],
        comparison: bool,
        quote_currency: Option<&str>,
    ) -> Result<Self> {
        let unit = equity_unit(quote_currency);
        let portfolios = results
            .iter()
            .map(|result| PortfolioReport::new(result, unit))
            .collect();
        let single_equity = match (comparison, results) {
            (false, [result]) => Some(result.equity_curve.clone()),
            _ => None,
        };
        let comparison_baseline = (comparison
            && !results.iter().any(|result| result.strategy_name == "DCA"))
        .then(|| results.first().map(|result| result.strategy_name.clone()))
        .flatten();
        let comparison = if comparison {
            let baseline = results
                .iter()
                .find(|result| result.strategy_name == "DCA")
                .or_else(|| results.first())
                .ok_or_else(|| anyhow::anyhow!("Missing comparison baseline"))?;
            Some(
                results
                    .iter()
                    .map(|r| ComparisonPortfolio {
                        name: r.strategy_name.clone(),
                        final_equity: r.final_value,
                        difference_vs_dca: r.final_value - baseline.final_value,
                        max_drawdown: r.max_drawdown,
                        mean_asset_weight: r.mean_asset_weight.unwrap_or_default(),
                        skipped_buys: r.skipped_buys,
                        below_minimum_buys: r.below_minimum_buys,
                        warnings: strategy_warnings(r),
                        equity: r.equity_curve.clone(),
                    })
                    .collect(),
            )
        } else {
            None
        };
        Ok(Self {
            portfolios,
            comparison,
            comparison_baseline,
            quote_currency: quote_currency.map(str::to_owned),
            single_equity,
            equity_x_is_mark_index: false,
            window_summary: None,
            legs: Vec::new(),
        })
    }

    pub fn portfolio<'a>(
        result: &PortfolioResult,
        legs: impl IntoIterator<Item = (&'a LegSummary, &'a str)>,
        quote_currency: Option<&str>,
    ) -> Result<Self> {
        let mut report =
            Self::with_currency(std::slice::from_ref(&result.result), false, quote_currency)?;
        if let Some(calendar) = &result.calendar_metrics {
            report.equity_x_is_mark_index = true;
            let rows = &mut report.portfolios[0].rows;
            if let Some((label, value)) = rows
                .iter_mut()
                .find(|(label, _)| label == "Longest funded wait")
            {
                *label = "Longest funded wait (observed bars)".into();
                *value = format!("{} bar-hours", result.result.max_reserve_wait_hours);
            }
            if let Some((label, value)) = rows.iter_mut().find(|(label, _)| label == "CAGR") {
                *label = "CAGR (elapsed time)".into();
                *value = match (calendar.cagr, calendar.cagr_unavailable_reason) {
                    (Some(cagr), _) if (cagr * 100.0).is_finite() => {
                        format!("{:.2}%", cagr * 100.0)
                    }
                    (Some(cagr), _) => format!("{cagr:.4e} (fraction)"),
                    (_, Some(CagrUnavailableReason::ZeroElapsedTime)) => {
                        "N/A (fewer than two valuation marks)".into()
                    }
                    (_, Some(CagrUnavailableReason::NonFinite)) => {
                        "N/A (annualized result is not finite)".into()
                    }
                    _ => "N/A".into(),
                };
            }
            rows.push((
                "Valuation calendar".into(),
                if calendar.elapsed_seconds == 0.0 {
                    "Fewer than two valuation marks; Sharpe and Sortino are not reported".into()
                } else if calendar.complete_regular_grid {
                    "Complete common grid".into()
                } else {
                    "Incomplete or irregular common grid; Sharpe and Sortino are not reported"
                        .into()
                },
            ));
        }
        // Portfolio legs share cash, but each leg keeps its own daily buy allowance.
        report.portfolios[0].rows.push((
            "Daily buy limit scope".into(),
            DAILY_BUY_LIMIT_SCOPE_LABEL.into(),
        ));
        report.legs = legs
            .into_iter()
            .map(|(leg, strategy)| LegReport {
                symbol: leg.symbol.clone(),
                strategy: strategy.to_owned(),
                final_quantity: leg.final_quantity,
                final_value: leg.final_value,
                executed_orders: leg.executed_orders,
                skipped_buys: leg.skipped_buys,
            })
            .collect();
        Ok(report)
    }

    pub fn walk_forward(result: &WalkForwardResult, quote_currency: Option<&str>) -> Result<Self> {
        anyhow::ensure!(
            result.bounds.len() == result.out_of_sample_results.len(),
            "Walk-forward window bounds must match the results"
        );
        let unit = equity_unit(quote_currency);
        let portfolios = result
            .out_of_sample_results
            .iter()
            .zip(&result.bounds)
            .enumerate()
            .map(|(index, (run, bounds))| {
                let mut portfolio = PortfolioReport::new(run, unit);
                portfolio.name = format!("Window {} — {}", index + 1, run.strategy_name);
                portfolio.rows.splice(
                    1..1,
                    [
                        ("History start (UTC)", bounds.history_start),
                        ("Test start (UTC, inclusive)", bounds.test_start),
                        ("Test end (UTC, inclusive)", bounds.test_last),
                    ]
                    .map(|(label, date)| {
                        (
                            label.into(),
                            date.to_rfc3339_opts(SecondsFormat::AutoSi, true),
                        )
                    }),
                );
                portfolio
            })
            .collect();
        Ok(Self {
            portfolios,
            comparison: None,
            comparison_baseline: None,
            quote_currency: quote_currency.map(str::to_owned),
            single_equity: None,
            equity_x_is_mark_index: false,
            legs: Vec::new(),
            window_summary: Some(WindowSummary {
                mean_return: result.total_oos_return,
                includes_external_flows: result
                    .out_of_sample_results
                    .iter()
                    .any(|run| run.cash_flow_metrics.is_some()),
                positive_fraction: result.consistency,
                selected_parameters: Vec::new(),
            }),
        })
    }

    pub fn optimized_walk_forward(
        result: &WalkForwardResult,
        optimization: &[qbt_engine::backtest::WindowOptimization],
        quote_currency: Option<&str>,
    ) -> Result<Self> {
        anyhow::ensure!(
            optimization.len() == result.bounds.len(),
            "Walk-forward selections must match the results"
        );
        let mut report = Self::walk_forward(result, quote_currency)?;
        if let Some(summary) = &mut report.window_summary {
            summary.selected_parameters = optimization
                .iter()
                .map(|fold| {
                    let selected = &fold.selected;
                    Ok(format!(
                        "Trial {}: {}",
                        selected.trial,
                        serde_json::to_string(&selected.parameters)?
                    ))
                })
                .collect::<Result<_>>()?;
        }
        Ok(report)
    }

    pub fn write_html(&self, output: &Path) -> Result<()> {
        std::fs::write(output, self.render()?)?;
        Ok(())
    }

    fn render(&self) -> Result<String> {
        anyhow::ensure!(
            !self.portfolios.is_empty(),
            "Report data contains no portfolios"
        );
        let unit = equity_unit(self.quote_currency.as_deref());
        let comparison = self
            .comparison
            .as_deref()
            .map(|curves| {
                anyhow::ensure!(
                    curves.len() == self.portfolios.len()
                        && curves
                            .iter()
                            .zip(&self.portfolios)
                            .all(|(curve, portfolio)| curve.name == portfolio.name),
                    "Comparison portfolios must match the report portfolios"
                );
                comparison_section(
                    curves,
                    unit,
                    self.comparison_baseline.as_deref().unwrap_or("DCA"),
                )
            })
            .transpose()?
            .unwrap_or_default();
        let single_chart = self
            .single_equity
            .as_deref()
            .map(|curve| {
                let x_label = if self.equity_x_is_mark_index {
                    "Valuation mark"
                } else {
                    "Hours from start"
                };
                let svg = equity_chart(&[(&self.portfolios[0].name, curve)], unit, x_label)?;
                Ok::<_, anyhow::Error>(format!(
                    "<section class=\"report-section\"><h2>Equity curve</h2>{svg}</section>"
                ))
            })
            .transpose()?
            .unwrap_or_default();
        let window_summary = self
            .window_summary
            .as_ref()
            .map(|summary| {
                let selections = if summary.selected_parameters.is_empty() {
                    String::new()
                } else {
                    let rows = summary.selected_parameters.iter().enumerate().map(|(index, value)| {
                        format!("<tr><td>{}</td><td>{}</td></tr>", index + 1, escape_html(value))
                    }).collect::<String>();
                    format!("<table><thead><tr><th>Window</th><th>Selected parameters</th></tr></thead><tbody>{rows}</tbody></table>")
                };
                format!(
                    "<section class=\"report-section\"><h2>Walk-forward summary</h2><table>{}{}</table>{selections}</section>",
                    html_row(if summary.includes_external_flows { "Mean window return (raw)" } else { "Mean window return" }, &format!("{:.2}%", summary.mean_return * 100.0)),
                    html_row("Profitable windows", &format!("{:.2}%", summary.positive_fraction * 100.0)),
                )
            })
            .unwrap_or_default();
        let sections: String = self
            .portfolios
            .iter()
            .map(PortfolioReport::render)
            .collect();

        let legs = if self.legs.is_empty() {
            String::new()
        } else {
            let rows = self.legs.iter().map(|leg| {
                format!(
                    "<tr><td>{}</td><td>{}</td><td>{}</td><td>{:.2} {}</td><td>{}</td><td>{}</td></tr>",
                    escape_html(&leg.symbol),
                    escape_html(&leg.strategy),
                    if leg.final_quantity != 0.0 && leg.final_quantity.abs() < 1e-8 {
                        format!("{:.8e}", leg.final_quantity)
                    } else {
                        format!("{:.8}", leg.final_quantity)
                    },
                    leg.final_value,
                    escape_html(unit),
                    leg.executed_orders,
                    leg.skipped_buys,
                )
            }).collect::<String>();
            format!(
                "\n<section class=\"report-section\"><h2>Legs</h2><table><thead><tr>\
                <th>Symbol</th><th>Strategy</th><th>Final quantity</th><th>Final value</th>\
                <th>Executed orders</th><th>Skipped buys</th></tr></thead><tbody>{rows}</tbody></table></section>"
            )
        };

        Ok(report_page(
            "QBT Report",
            &format!(
                "    {comparison}\n    {single_chart}\n    {window_summary}\n    {sections}{legs}"
            ),
            "",
        ))
    }
}

fn report_page(title: &str, content: &str, style: &str) -> String {
    format!(
        r#"
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; line-height: 1.6; max-width: 1200px; margin: 0 auto; padding: 20px; background: #f5f5f5; }}
        .report-section {{ background: white; margin-bottom: 30px; padding: 30px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }}
        h2 {{ color: #2c3e50; margin-top: 0; border-bottom: 2px solid #3498db; padding-bottom: 10px; }}
        table {{ width: 100%; border-collapse: collapse; }}
        tr:nth-child(even) {{ background: #f9f9f9; }}
        td {{ padding: 10px; border-bottom: 1px solid #e1e1e1; }}
        td:first-child {{ font-weight: 500; width: 200px; color: #555; }}
        svg {{ max-width: 100%; height: auto; }}
        .footer {{ text-align: center; color: #999; margin-top: 50px; font-size: 0.9em; }}
{style}    </style>
</head>
<body>
    <h1>{title}</h1>
{content}
    <div class="footer">Generated by QBT v0.1.0</div>
</body>
</html>
"#
    )
}

impl PortfolioReport {
    fn new(r: &BacktestResult, unit: &str) -> Self {
        let (total_return, cagr) = if r.cash_flow_metrics.is_some() {
            ("Total Return (raw)", "CAGR (raw)")
        } else {
            ("Total Return", "CAGR")
        };
        let mut rows = [
            ("Strategy", r.strategy_name.clone()),
            (
                "Initial Capital",
                format!("{:.2} {unit}", r.initial_capital),
            ),
            ("Final Value", format!("{:.2} {unit}", r.final_value)),
            (total_return, format!("{:.2}%", r.total_return * 100.0)),
            (cagr, format!("{:.2}%", r.cagr * 100.0)),
            ("Sharpe Ratio", format_ratio(r.sharpe_ratio)),
            ("Sortino Ratio", format_ratio(r.sortino_ratio)),
            ("Calmar Ratio", format_ratio(r.calmar_ratio)),
            ("Max Drawdown", format!("{:.2}%", r.max_drawdown * 100.0)),
            ("Ulcer Index", format!("{:.2}", r.ulcer_index)),
            ("Win Rate", format_win_rate(r.win_rate, r.num_trades)),
            (
                "Profit Factor",
                format_profit_factor(r.profit_factor, r.num_trades),
            ),
            ("Completed trades", r.num_trades.to_string()),
            (
                "Executed orders",
                r.executed_orders
                    .map_or_else(|| "N/A".into(), |count| count.to_string()),
            ),
        ]
        .into_iter()
        .map(|(label, value)| (label.to_owned(), value))
        .collect::<Vec<_>>();
        if let Some(metrics) = &r.cash_flow_metrics {
            rows.push(("TWR".into(), format!("{:.2}%", metrics.twr * 100.0)));
            rows.push(("TWR method".into(), metrics.twr_method.id().into()));
            rows.push((
                "XIRR".into(),
                metrics
                    .xirr
                    .map_or_else(|| "N/A".into(), |rate| format!("{:.2}%", rate * 100.0)),
            ));
        }
        if let Some(reserve) = r.dip_reserve {
            rows.push(("Unspent reserve".into(), format!("{reserve:.2} {unit}")));
            rows.push((
                "Longest funded wait".into(),
                format!("{} hours", r.max_reserve_wait_hours),
            ));
        }
        Self {
            name: r.strategy_name.clone(),
            rows,
        }
    }

    fn render(&self) -> String {
        let rows: String = self
            .rows
            .iter()
            .map(|(label, value)| match label.as_str() {
                // Older report-data files stored these labels and hard-coded dollar signs.
                "Trades" => html_row("Completed trades", value),
                "Initial Capital" | "Final Value" => {
                    if let Some(amount) = value.strip_prefix('$') {
                        html_row(label, &format!("{amount} units"))
                    } else {
                        html_row(label, value)
                    }
                }
                _ => html_row(label, value),
            })
            .collect();
        format!(
            "<div class=\"report-section\"><h2>{}</h2><table>{rows}</table></div>",
            escape_html(&self.name)
        )
    }
}

fn equity_unit(quote_currency: Option<&str>) -> &str {
    known_quote_currency(quote_currency).unwrap_or("units")
}

fn known_quote_currency(quote_currency: Option<&str>) -> Option<&str> {
    quote_currency
        .map(str::trim)
        .filter(|unit| !unit.is_empty())
}

fn html_row(label: &str, value: &str) -> String {
    format!(
        "<tr><td><b>{}</b></td><td>{}</td></tr>",
        escape_html(label),
        escape_html(value)
    )
}

fn escape_html(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

fn comparison_section(
    results: &[ComparisonPortfolio],
    unit: &str,
    baseline_name: &str,
) -> Result<String> {
    use std::fmt::Write;

    let curves: Vec<_> = results
        .iter()
        .map(|r| (r.name.as_str(), r.equity.as_slice()))
        .collect();
    let svg = equity_chart(&curves, unit, "Hours from start")?;
    let unit = escape_html(unit);
    let mut rows = String::new();
    for r in results {
        writeln!(
            rows,
            "<tr><td>{}</td><td>{:.2} {unit}</td><td>{:+.2} {unit}</td><td>{:.2}%</td><td>{:.2}%</td><td>{}</td><td>{}</td></tr>",
            escape_html(&r.name),
            r.final_equity,
            r.difference_vs_dca,
            r.max_drawdown * 100.0,
            r.mean_asset_weight * 100.0,
            r.skipped_buys,
            r.below_minimum_buys
        )?;
    }
    let warnings: String = results
        .iter()
        .flat_map(|result| {
            result.warnings.iter().map(move |warning| {
                format!(
                    "<p><strong>{}</strong>: {}</p>",
                    escape_html(&result.name),
                    escape_html(warning)
                )
            })
        })
        .collect();
    Ok(format!(
        "<section class=\"report-section\"><h2>Strategy comparison</h2>{svg}<table><thead><tr><th>Portfolio</th><th>Final equity</th><th>vs {} ({unit})</th><th>Max drawdown</th><th>Mean asset weight</th><th>Skipped buys</th><th>Below minimum buys</th></tr></thead><tbody>{rows}</tbody></table>{warnings}</section>",
        escape_html(baseline_name)
    ))
}

fn equity_chart(curves: &[(&str, &[f64])], unit: &str, x_label: &str) -> Result<String> {
    use plotters::prelude::*;

    let bars = curves.first().map_or(0, |(_, equity)| equity.len());
    anyhow::ensure!(
        bars > 0
            && curves.iter().all(|(_, equity)| {
                equity.len() == bars && equity.iter().all(|value| value.is_finite())
            }),
        "Equity charts require equal-length, non-empty finite curves"
    );
    let mut svg = String::new();
    {
        let area = SVGBackend::with_string(&mut svg, (960, 400)).into_drawing_area();
        area.fill(&WHITE)?;
        let values = curves.iter().flat_map(|(_, equity)| equity.iter()).copied();
        let low = values.clone().fold(f64::INFINITY, f64::min);
        let high = values.fold(f64::NEG_INFINITY, f64::max);
        let pad = ((high - low) * 0.05).max(0.01);
        let mut chart = ChartBuilder::on(&area)
            .margin(12)
            .x_label_area_size(40)
            .y_label_area_size(70)
            .build_cartesian_2d(0..bars.max(2) - 1, low - pad..high + pad)?;
        chart
            .configure_mesh()
            .x_desc(x_label)
            .y_desc(format!("Equity ({unit})"))
            .draw()?;
        for (i, (name, equity)) in curves.iter().enumerate() {
            let color = Palette99::pick(i).to_rgba();
            chart
                .draw_series(
                    LineSeries::new(equity.iter().copied().enumerate(), color.stroke_width(2))
                        .point_size(if bars == 1 { 3 } else { 0 }),
                )?
                .label(*name)
                .legend(move |(x, y)| {
                    PathElement::new([(x, y), (x + 18, y)], color.stroke_width(2))
                });
        }
        chart
            .configure_series_labels()
            .background_style(WHITE.mix(0.85))
            .draw()?;
        area.present()?;
    }
    Ok(svg)
}

#[cfg(test)]
mod tests {
    use super::*;
    use qbt_engine::backtest::{BacktestResult, Trade};
    use qbt_engine::metrics::ProfitFactor;

    #[test]
    fn test_generate_report() {
        let results = vec![BacktestResult {
            strategy_name: "Test Strategy".into(),
            mean_asset_weight: None,
            dip_reserve: None,
            max_reserve_wait_hours: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            initial_capital: 10000.0,
            final_value: 12000.0,
            total_return: 0.2,
            cagr: 0.15,
            sharpe_ratio: Some(1.5),
            sortino_ratio: Some(2.0),
            calmar_ratio: Some(3.0),
            max_drawdown: 0.05,
            ulcer_index: 1.0,
            win_rate: Some(0.6),
            profit_factor: Some(ProfitFactor::Finite(1.8)),
            num_trades: 10,
            executed_orders: Some(12),
            equity_curve: vec![10000.0, 10500.0, 11000.0, 12000.0],
            cash_flow_metrics: None,
            trade_log: vec![Trade {
                entry_time: chrono::Utc::now(),
                exit_time: Some(chrono::Utc::now()),
                entry_price: 100.0,
                exit_price: Some(110.0),
                quantity: 1.0,
                pnl: Some(10.0),
            }],
        }];

        let tmp_path = std::env::temp_dir().join("test_report.html");
        HtmlReport::generate(&results, &tmp_path).unwrap();
        assert!(tmp_path.exists());
    }

    #[test]
    fn summary_and_html_preserve_metric_edge_cases() {
        use serde_json::{Value, json};

        let result = |name: &str, win_rate, profit_factor, num_trades| BacktestResult {
            strategy_name: name.into(),
            mean_asset_weight: None,
            dip_reserve: None,
            max_reserve_wait_hours: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            initial_capital: 100.0,
            final_value: 100.0,
            total_return: 0.0,
            cagr: 0.0,
            sharpe_ratio: None,
            sortino_ratio: None,
            calmar_ratio: None,
            max_drawdown: 0.0,
            ulcer_index: 0.0,
            win_rate,
            profit_factor,
            num_trades,
            executed_orders: Some(0),
            equity_curve: vec![100.0],
            trade_log: Vec::new(),
            cash_flow_metrics: None,
        };
        let cases = [
            (
                result("No trades", None, None, 0),
                "N/A (no closed trades)",
                "N/A (no closed trades)",
                Value::Null,
                Value::Null,
            ),
            (
                result("Loss", Some(0.0), Some(ProfitFactor::Finite(0.0)), 1),
                "0.0%",
                "0.00",
                json!(0.0),
                json!(0.0),
            ),
            (
                result("Win", Some(1.0), Some(ProfitFactor::Infinite), 1),
                "100.0%",
                "∞ (no realized losses)",
                json!(1.0),
                json!("infinite"),
            ),
        ];
        let base_path =
            std::env::temp_dir().join(format!("qbt-report-metrics-{}", std::process::id()));
        let html_path = base_path.with_extension("html");
        let json_path = base_path.with_extension("json");

        for (result, expected_rate, expected_factor, json_rate, json_factor) in cases {
            let results = [result];
            HtmlReport::generate(&results, &html_path).unwrap();
            let html = std::fs::read_to_string(&html_path).unwrap();
            assert!(html.contains(&format!("Win Rate</b></td><td>{expected_rate}</td>")));
            assert!(html.contains(&format!("Profit Factor</b></td><td>{expected_factor}</td>")));
            assert!(html.contains("Sharpe Ratio</b></td><td>N/A</td>"));
            json::summary(&json_path, &results).unwrap();
            let data: Value = serde_json::from_slice(&std::fs::read(&json_path).unwrap()).unwrap();
            let portfolio = &data["portfolios"][0];
            assert_eq!(portfolio["win_rate"], json_rate);
            assert_eq!(portfolio["profit_factor"], json_factor);
            assert_eq!(portfolio["sharpe_ratio"], Value::Null);
        }

        std::fs::remove_file(html_path).unwrap();
        std::fs::remove_file(json_path).unwrap();
    }

    #[test]
    fn comparison_uses_first_strategy_when_dca_is_absent() {
        let result = |name: &str, final_value: f64| BacktestResult {
            strategy_name: name.into(),
            mean_asset_weight: None,
            dip_reserve: None,
            max_reserve_wait_hours: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            initial_capital: 100.0,
            final_value,
            total_return: final_value / 100.0 - 1.0,
            cagr: 0.0,
            sharpe_ratio: None,
            sortino_ratio: None,
            calmar_ratio: None,
            max_drawdown: 0.0,
            ulcer_index: 0.0,
            win_rate: None,
            profit_factor: None,
            num_trades: 0,
            executed_orders: Some(0),
            equity_curve: vec![100.0, final_value],
            trade_log: Vec::new(),
            cash_flow_metrics: None,
        };
        let results = vec![result("MomentumSMA", 110.0), result("DipDCA", 120.0)];

        let report = ReportData::new(&results, true).unwrap();
        let html = report.render().unwrap();

        assert!(html.contains("vs MomentumSMA (units)"));
        assert!(html.contains("+0.00 units"));
        assert!(html.contains("+10.00 units"));

        let summary_path =
            std::env::temp_dir().join(format!("qbt-report-comparison-{}.json", std::process::id()));
        json::summary(&summary_path, &results).unwrap();
        let summary: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&summary_path).unwrap()).unwrap();
        assert_eq!(summary["portfolios"][0]["difference_vs_momentumsma"], 0.0);
        assert_eq!(summary["portfolios"][1]["difference_vs_momentumsma"], 10.0);
        std::fs::remove_file(summary_path).unwrap();

        let dca_results = vec![result("MomentumSMA", 110.0), result("DCA", 105.0)];
        let dca_report = ReportData::new(&dca_results, true).unwrap();
        let dca_html = dca_report.render().unwrap();
        assert!(dca_html.contains("vs DCA (units)"));
        let saved_data = serde_json::to_value(&dca_report).unwrap();
        assert!(saved_data.get("comparison_baseline").is_none());

        let summary_path = std::env::temp_dir().join(format!(
            "qbt-report-dca-comparison-{}.json",
            std::process::id()
        ));
        json::summary(&summary_path, &dca_results).unwrap();
        let summary: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&summary_path).unwrap()).unwrap();
        assert_eq!(summary["portfolios"][0]["difference_vs_dca"], 5.0);
        assert_eq!(summary["portfolios"][1]["difference_vs_dca"], 0.0);
        assert!(
            summary["portfolios"][0]
                .get("difference_vs_momentumsma")
                .is_none()
        );
        std::fs::remove_file(summary_path).unwrap();
    }

    #[test]
    fn escape_html_escapes_special_characters_and_quotes() {
        assert_eq!(
            escape_html(r#"<a href="x" title='y'>&</a>"#),
            "&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;"
        );
    }

    #[test]
    fn below_minimum_without_fills_warns_in_json_and_comparison_html() {
        use serde_json::{Value, json};

        let result = |name: &str, executed_orders, below_minimum_buys| BacktestResult {
            strategy_name: name.into(),
            mean_asset_weight: None,
            dip_reserve: None,
            max_reserve_wait_hours: 0,
            skipped_buys: below_minimum_buys,
            below_minimum_buys,
            initial_capital: 100.0,
            final_value: 100.0,
            total_return: 0.0,
            cagr: 0.0,
            sharpe_ratio: None,
            sortino_ratio: None,
            calmar_ratio: None,
            max_drawdown: 0.0,
            ulcer_index: 0.0,
            win_rate: None,
            profit_factor: None,
            num_trades: 0,
            executed_orders,
            equity_curve: vec![100.0],
            trade_log: Vec::new(),
            cash_flow_metrics: None,
        };
        let no_fills = result("VolAdjustedDCA<&>", Some(0), 4);
        let normal = result("DCA", Some(1), 0);
        let summary_path =
            std::env::temp_dir().join(format!("qbt-report-warnings-{}.json", std::process::id()));

        json::summary(&summary_path, &[no_fills.clone(), normal.clone()]).unwrap();
        let summary: Value =
            serde_json::from_slice(&std::fs::read(&summary_path).unwrap()).unwrap();
        assert_eq!(
            summary["portfolios"][0]["warnings"],
            json!(["no fills: every buy was below min_notional"])
        );
        assert!(summary["portfolios"][1].get("warnings").is_none());

        let report = ReportData::new(&[no_fills], true).unwrap();
        let html = report.render().unwrap();
        assert!(html.contains("<strong>VolAdjustedDCA&lt;&amp;&gt;</strong>: no fills: every buy was below min_notional"));
        assert!(html.contains("<tr><td>VolAdjustedDCA&lt;&amp;&gt;</td>"));
        std::fs::remove_file(summary_path).unwrap();
    }
}
