use crate::escape_html;
use qbt_engine::{
    search::TrialMetrics,
    stress::{Distribution, ScenarioResult, StressOutput},
};
use std::fmt::Write;

pub fn render_html(output: &StressOutput) -> String {
    let mut html = String::from(
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">\
         <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\
         <title>QBT stress scenarios</title><style>body{font-family:system-ui;margin:2rem}\
         table{border-collapse:collapse}th,td{padding:.35rem .7rem;border:1px solid #999}\
         section{margin:2rem 0;overflow:auto}</style></head><body><h1>Stress scenarios</h1>",
    );
    let _ = write!(
        html,
        "<p>Quantiles: {}. Undefined values are shown as N/A.</p>",
        escape_html(output.quantile_convention)
    );
    html.push_str("<section><h2>Reference baseline</h2>");
    metrics(&mut html, &output.outcome.baseline);
    html.push_str("</section>");
    for scenario in &output.outcome.scenarios {
        let _ = write!(
            html,
            "<section><h2>{}</h2><p>Fee multiplier: {} · Slippage add: {}</p>",
            escape_html(&scenario.id),
            scenario.definition.fee_multiplier,
            scenario.definition.slippage_add
        );
        match &scenario.outcome {
            ScenarioResult::Cost { result } => metrics(&mut html, result),
            ScenarioResult::Bootstrap { samples, summary } => {
                if let Some(b) = scenario.definition.bootstrap {
                    let _ = write!(
                        html,
                        "<p>Block bars: {} · Samples: {} · Seed: {} · Failed samples: {}</p>",
                        b.block_bars,
                        b.samples,
                        b.seed,
                        samples.iter().filter(|s| s.error.is_some()).count()
                    );
                }
                html.push_str("<table><thead><tr><th>Metric</th><th>Defined</th><th>Undefined</th>\
                    <th>Mean</th><th>P05</th><th>P25</th><th>P50</th><th>P75</th><th>P95</th></tr></thead><tbody>");
                distribution(&mut html, "Total return", &summary.total_return);
                distribution(&mut html, "Max drawdown", &summary.max_drawdown);
                distribution(&mut html, "Sharpe ratio", &summary.sharpe_ratio);
                html.push_str("</tbody></table>");
            }
        }
        html.push_str("</section>");
    }
    html.push_str("</body></html>");
    html
}

fn value(value: Option<f64>) -> String {
    value
        .filter(|x| x.is_finite())
        .map_or_else(|| "N/A".to_owned(), |x| format!("{x:.6}"))
}

fn metrics(html: &mut String, m: &TrialMetrics) {
    html.push_str("<table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody>");
    for (name, entry) in [
        ("Total return", Some(m.total_return)),
        ("CAGR", Some(m.cagr)),
        ("Max drawdown", Some(m.max_drawdown)),
        ("Sharpe ratio", m.sharpe_ratio),
        ("Sortino ratio", m.sortino_ratio),
        ("Calmar ratio", m.calmar_ratio),
        ("Ulcer index", Some(m.ulcer_index)),
        ("Win rate", m.win_rate),
        ("Final value", Some(m.final_value)),
    ] {
        let _ = write!(
            html,
            "<tr><th scope=\"row\">{name}</th><td>{}</td></tr>",
            value(entry)
        );
    }
    let _ = write!(
        html,
        "<tr><th scope=\"row\">Completed trades</th><td>{}</td></tr>\
        <tr><th scope=\"row\">Executed orders</th><td>{}</td></tr>",
        m.num_trades,
        m.executed_orders
            .map_or_else(|| "N/A".to_owned(), |n| n.to_string())
    );
    html.push_str("</tbody></table>");
}

fn distribution(html: &mut String, name: &str, d: &Distribution) {
    let _ = write!(
        html,
        "<tr><th scope=\"row\">{name}</th><td>{}</td><td>{}</td>",
        d.count_defined, d.count_undefined
    );
    for entry in [d.mean, d.p05, d.p25, d.p50, d.p75, d.p95] {
        let _ = write!(html, "<td>{}</td>", value(entry));
    }
    html.push_str("</tr>");
}
