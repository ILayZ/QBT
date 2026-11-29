pub mod json;

use crate::backtest::BacktestResult;
use crate::metrics::{format_profit_factor, format_ratio, format_win_rate};
use anyhow::Result;
use std::path::Path;

use serde::{Deserialize, Serialize};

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

/// Data needed to render the report without access to the simulation.
#[derive(Serialize, Deserialize)]
pub struct ReportData {
    portfolios: Vec<PortfolioReport>,
    comparison: Option<Vec<ComparisonPortfolio>>,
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
    equity: Vec<f64>,
}

impl ReportData {
    pub fn new(results: &[BacktestResult], comparison: bool) -> Result<Self> {
        let portfolio_report = |r: &BacktestResult| {
            let mut rows = [
                ("Strategy", r.strategy_name.as_str()),
                ("Initial Capital", &format!("${:.2}", r.initial_capital)),
                ("Final Value", &format!("${:.2}", r.final_value)),
                ("Total Return", &format!("{:.2}%", r.total_return * 100.0)),
                ("CAGR", &format!("{:.2}%", r.cagr * 100.0)),
                ("Sharpe Ratio", &format_ratio(r.sharpe_ratio)),
                ("Sortino Ratio", &format_ratio(r.sortino_ratio)),
                ("Calmar Ratio", &format_ratio(r.calmar_ratio)),
                ("Max Drawdown", &format!("{:.2}%", r.max_drawdown * 100.0)),
                ("Ulcer Index", &format!("{:.2}", r.ulcer_index)),
                ("Win Rate", &format_win_rate(r.win_rate, r.num_trades)),
                (
                    "Profit Factor",
                    &format_profit_factor(r.profit_factor, r.num_trades),
                ),
                ("Trades", &r.num_trades.to_string()),
            ]
            .into_iter()
            .map(|(label, value)| (label.to_owned(), value.to_owned()))
            .collect::<Vec<_>>();

            if let Some(reserve) = r.dip_reserve {
                rows.push(("Unspent reserve".into(), format!("${reserve:.2}")));
                rows.push((
                    "Longest funded wait".into(),
                    format!("{} hours", r.max_reserve_wait_hours),
                ));
            }
            PortfolioReport {
                name: r.strategy_name.clone(),
                rows,
            }
        };
        let portfolios = results.iter().map(portfolio_report).collect();
        let comparison = if comparison {
            let dca = results
                .iter()
                .find(|r| r.strategy_name == "DCA")
                .ok_or_else(|| anyhow::anyhow!("Missing DCA baseline"))?;
            Some(
                results
                    .iter()
                    .map(|r| ComparisonPortfolio {
                        name: r.strategy_name.clone(),
                        final_equity: r.final_value,
                        difference_vs_dca: r.final_value - dca.final_value,
                        max_drawdown: r.max_drawdown,
                        mean_asset_weight: r.mean_asset_weight.unwrap_or_default(),
                        skipped_buys: r.skipped_buys,
                        below_minimum_buys: r.below_minimum_buys,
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
        })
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
                comparison_section(curves)
            })
            .transpose()?
            .unwrap_or_default();
        let sections: String = self
            .portfolios
            .iter()
            .map(PortfolioReport::render)
            .collect();

        Ok(format!(
            r#"
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>QBT Report</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; line-height: 1.6; max-width: 1200px; margin: 0 auto; padding: 20px; background: #f5f5f5; }}
        .report-section {{ background: white; margin-bottom: 30px; padding: 30px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }}
        h2 {{ color: #2c3e50; margin-top: 0; border-bottom: 2px solid #3498db; padding-bottom: 10px; }}
        table {{ width: 100%; border-collapse: collapse; }}
        tr:nth-child(even) {{ background: #f9f9f9; }}
        td {{ padding: 10px; border-bottom: 1px solid #e1e1e1; }}
        td:first-child {{ font-weight: 500; width: 200px; color: #555; }}
        .equity-chart {{ width: 100%; height: 300px; margin: 20px 0; }}
        .footer {{ text-align: center; color: #999; margin-top: 50px; font-size: 0.9em; }}
    </style>
</head>
<body>
    <h1>QBT Report</h1>
    {comparison}
    {}
    <div class="footer">Generated by QBT v0.1.0</div>
</body>
</html>
"#,
            sections
        ))
    }
}

impl PortfolioReport {
    fn render(&self) -> String {
        let rows: String = self
            .rows
            .iter()
            .map(|(label, value)| {
                format!(
                    "<tr><td><b>{}</b></td><td>{}</td></tr>",
                    escape_html(label),
                    escape_html(value)
                )
            })
            .collect();
        format!(
            "<div class=\"report-section\"><h2>{}</h2><table>{rows}</table></div>",
            escape_html(&self.name)
        )
    }
}

fn escape_html(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

fn comparison_section(results: &[ComparisonPortfolio]) -> Result<String> {
    use plotters::prelude::*;
    use std::fmt::Write;

    let bars = results.first().map_or(0, |r| r.equity.len());
    anyhow::ensure!(
        bars > 0
            && results.iter().all(|r| {
                r.equity.len() == bars && r.equity.iter().all(|value| value.is_finite())
            }),
        "Comparison portfolios require equal-length, non-empty equity curves"
    );
    let mut rows = String::new();
    let mut svg = String::new();
    {
        let area = SVGBackend::with_string(&mut svg, (960, 400)).into_drawing_area();
        area.fill(&WHITE)?;
        let values = results.iter().flat_map(|r| &r.equity).copied();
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
            .x_desc("Hours from start")
            .y_desc("Equity ($)")
            .draw()?;
        for (i, r) in results.iter().enumerate() {
            let color = Palette99::pick(i).to_rgba();
            chart
                .draw_series(LineSeries::new(
                    r.equity.iter().copied().enumerate(),
                    color.stroke_width(2),
                ))?
                .label(r.name.as_str())
                .legend(move |(x, y)| {
                    PathElement::new([(x, y), (x + 18, y)], color.stroke_width(2))
                });
            writeln!(
                rows,
                "<tr><td>{}</td><td>${:.2}</td><td>{:+.2}</td><td>{:.2}%</td><td>{:.2}%</td><td>{}</td><td>{}</td></tr>",
                escape_html(&r.name),
                r.final_equity,
                r.difference_vs_dca,
                r.max_drawdown * 100.0,
                r.mean_asset_weight * 100.0,
                r.skipped_buys,
                r.below_minimum_buys
            )?;
        }
        chart
            .configure_series_labels()
            .background_style(WHITE.mix(0.85))
            .draw()?;
        area.present()?;
    }
    Ok(format!(
        "<section class=\"report-section\"><h2>Strategy comparison</h2><style>svg{{max-width:100%;height:auto}}</style>{svg}<table><thead><tr><th>Portfolio</th><th>Final equity</th><th>vs DCA ($)</th><th>Max drawdown</th><th>Mean asset weight</th><th>Skipped buys</th><th>Below minimum buys</th></tr></thead><tbody>{rows}</tbody></table></section>"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backtest::{BacktestResult, Trade};
    use crate::metrics::ProfitFactor;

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
            equity_curve: vec![10000.0, 10500.0, 11000.0, 12000.0],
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
}
