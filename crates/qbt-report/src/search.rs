use crate::{escape_html, format_ratio, known_quote_currency, report_page};
use anyhow::{Context, Result, ensure};
use qbt_engine::search::{SearchDirection, SearchMetric, SearchOutput, Trial};
use serde_json::Value;
use std::collections::{HashMap, HashSet, VecDeque};
use std::fmt::Write;

pub const MAX_SLICES: usize = 50;

#[derive(Debug)]
pub struct Heatmap {
    pub slices: Vec<Slice>,
    pub metric: String,
    pub direction: String,
}

#[derive(Debug)]
pub struct Slice {
    pub fixed: Vec<(String, Value)>,
    pub x: Vec<Value>,
    pub y: Vec<Value>,
    pub cells: Vec<Vec<Cell>>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Cell {
    NotSampled,
    Failed { trial: usize, error: String },
    Undefined { trial: usize },
    Score { trial: usize, score: f64 },
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum CellKey {
    Null,
    Bool(bool),
    Number(u64),
    String(String),
    Other(String),
}

impl CellKey {
    fn from_value(value: &Value) -> Self {
        match value {
            Value::Null => Self::Null,
            Value::Bool(b) => Self::Bool(*b),
            Value::Number(n) => match n.as_f64() {
                Some(f) => Self::Number(if f == 0.0 {
                    0.0_f64.to_bits()
                } else {
                    f.to_bits()
                }),
                None => Self::Other(value.to_string()),
            },
            Value::String(s) => Self::String(s.clone()),
            _ => Self::Other(value.to_string()),
        }
    }
}

pub fn heatmap(
    output: &SearchOutput,
    x: &str,
    y: Option<&str>,
    fixed: &[(String, Value)],
) -> Result<Heatmap> {
    ensure!(
        output.version == 1,
        "Unsupported search output version {}",
        output.version
    );
    let space = &output.spec.space;
    let index_of = |id: &str| {
        space
            .iter()
            .position(|domain| domain.id == id)
            .with_context(|| format!("Unknown search dimension '{id}'"))
    };
    let x = index_of(x)?;
    let y = y.map(index_of).transpose()?;
    ensure!(Some(x) != y, "Choose distinct x and y dimensions");
    let other: Vec<_> = (0..space.len())
        .filter(|&i| i != x && Some(i) != y)
        .collect();
    let mut domains = output.spec.domain_values()?;
    for (domain, values) in space.iter().zip(&domains) {
        ensure!(!values.is_empty(), "Search domain '{}' is empty", domain.id);
    }

    let mut fixed_dimensions = HashSet::new();
    for (id, value) in fixed {
        let dimension = index_of(id)?;
        ensure!(
            other.contains(&dimension),
            "Cannot fix axis dimension '{id}'"
        );
        ensure!(fixed_dimensions.insert(dimension), "Duplicate --fix '{id}'");
        let values = &mut domains[dimension];
        let target = CellKey::from_value(value);
        let selected = values
            .iter()
            .find(|candidate| CellKey::from_value(candidate) == target);
        let selected =
            selected.with_context(|| format!("Value {value} is outside the domain for '{id}'"))?;
        *values = vec![selected.clone()];
    }

    let slice_count = other
        .iter()
        .try_fold(1usize, |count, &i| count.checked_mul(domains[i].len()))
        .context("Search slice count overflow; fix more dimensions with --fix")?;
    ensure!(
        slice_count <= MAX_SLICES,
        "Too many slices ({slice_count}); fix more dimensions with --fix"
    );

    sort_axis(&mut domains[x]);
    if let Some(y) = y {
        sort_axis(&mut domains[y]);
    }
    let x_values = &domains[x];
    let y_values = y.map(|i| domains[i].as_slice()).unwrap_or_default();
    let keys: Vec<Vec<_>> = domains
        .iter()
        .map(|values| values.iter().map(CellKey::from_value).collect())
        .collect();
    let mut trials = HashMap::<_, VecDeque<_>>::new();
    for trial in &output.outcome.trials {
        let parameters = space
            .iter()
            .map(|domain| {
                trial
                    .parameters
                    .get(&domain.id)
                    .map(CellKey::from_value)
                    .with_context(|| {
                        format!("Trial {} is missing parameter '{}'", trial.id, domain.id)
                    })
            })
            .collect::<Result<Vec<_>>>()?;
        trials.entry(parameters).or_default().push_back(trial);
    }

    let mut slices = Vec::with_capacity(slice_count);
    let mut key = vec![CellKey::Null; space.len()];
    for mut ordinal in 0..slice_count {
        let mut fixed = Vec::with_capacity(other.len());
        for &i in other.iter().rev() {
            let index = ordinal % domains[i].len();
            ordinal /= domains[i].len();
            fixed.push((space[i].id.clone(), domains[i][index].clone()));
            key[i].clone_from(&keys[i][index]);
        }
        fixed.reverse();
        let cells = (0..y_values.len().max(1))
            .map(|row| {
                if let Some(y) = y {
                    key[y].clone_from(&keys[y][row]);
                }
                keys[x]
                    .iter()
                    .map(|value| {
                        key[x].clone_from(value);
                        trials
                            .get_mut(&key)
                            .and_then(VecDeque::pop_front)
                            .map_or(Cell::NotSampled, Cell::from)
                    })
                    .collect()
            })
            .collect();
        slices.push(Slice {
            fixed,
            x: x_values.clone(),
            y: y_values.to_vec(),
            cells,
        });
    }

    let objective = &output.spec.objective;
    Ok(Heatmap {
        slices,
        metric: serde_json::to_value(objective.metric)?
            .as_str()
            .unwrap()
            .to_owned(),
        direction: serde_json::to_value(objective.direction)?
            .as_str()
            .unwrap()
            .to_owned(),
    })
}

fn sort_axis(values: &mut [Value]) {
    if values.iter().all(Value::is_number) {
        values.sort_by(|left, right| left.as_f64().unwrap().total_cmp(&right.as_f64().unwrap()));
    }
}

impl From<&Trial> for Cell {
    fn from(trial: &Trial) -> Self {
        if let Some(error) = &trial.error {
            Self::Failed {
                trial: trial.id,
                error: error.clone(),
            }
        } else if let Some(score) = trial.score.filter(|score| score.is_finite()) {
            Self::Score {
                trial: trial.id,
                score,
            }
        } else {
            Self::Undefined { trial: trial.id }
        }
    }
}

#[derive(Clone, Copy)]
enum Unit<'a> {
    Percent,
    Unitless,
    Currency(Option<&'a str>),
}

impl<'a> Unit<'a> {
    fn for_metric(metric: SearchMetric, quote_currency: Option<&'a str>) -> Self {
        match metric {
            SearchMetric::TotalReturn
            | SearchMetric::Cagr
            | SearchMetric::MaxDrawdown
            | SearchMetric::WinRate => Self::Percent,
            SearchMetric::SharpeRatio
            | SearchMetric::SortinoRatio
            | SearchMetric::CalmarRatio
            | SearchMetric::UlcerIndex => Self::Unitless,
            SearchMetric::FinalValue => Self::Currency(known_quote_currency(quote_currency)),
        }
    }

    fn label(self) -> &'a str {
        match self {
            Self::Percent => "%",
            Self::Unitless => "unitless",
            Self::Currency(currency) => currency.unwrap_or("unspecified"),
        }
    }

    fn format(self, score: f64) -> String {
        let score = if score == 0.0 { 0.0 } else { score };
        match self {
            Self::Percent => {
                let percent = score * 100.0;
                if percent.is_finite() {
                    format!("{percent:.2}%")
                } else {
                    format!("{score:.0}00.00%")
                }
            }
            Self::Currency(Some(currency)) => format!("{score:.2} {currency}"),
            Self::Unitless | Self::Currency(None) => format_ratio(Some(score)),
        }
    }
}

const HEATMAP_STYLE: &str = r#"        .table-scroll { overflow-x: auto; margin: 20px 0; }
        table caption { text-align: left; font-weight: 600; }
        th { text-align: left; padding: 10px; }
        .heatmap th, .heatmap td { text-align: center; white-space: nowrap; }
        .heatmap td:first-child, .trials td:first-child { width: auto; color: inherit; }
        .heatmap td[data-trial-id] { padding: 0; }
        .heatmap td a { display: block; padding: 10px; color: inherit; }
        .cell-missing { color: #555; background: #f1f5f9; }
        .cell-failed { color: #7f1d1d; background: #fee2e2; }
        .cell-undefined { color: #854d0e; background: #fef9c3; }
        .cell-score { background: #e2e8f0; }
        .trials td { vertical-align: top; }
        .trials code { white-space: pre-wrap; overflow-wrap: anywhere; }
        .trials .best { background: #dcfce7; }
        .trials tr:target { outline: 2px solid #3498db; outline-offset: -2px; }
"#;

pub fn render_html(
    output: &SearchOutput,
    x: &str,
    y: Option<&str>,
    fixed: &[(String, Value)],
) -> Result<String> {
    let heatmap = heatmap(output, x, y, fixed)?;
    let direction = output.spec.objective.direction;
    let unit = Unit::for_metric(
        output.spec.objective.metric,
        output.dataset.quote_currency.as_deref(),
    );
    let mut content = format!(
        "<section class=\"report-section\"><h2>Heatmap</h2>\
         <p>Metric <strong>{}</strong> · Unit <strong>{}</strong> · Direction <strong>{}</strong></p>",
        escape_html(&heatmap.metric),
        escape_html(unit.label()),
        escape_html(&heatmap.direction),
    );
    for slice in &heatmap.slices {
        render_slice(&mut content, slice, x, y, unit, direction)?;
    }
    content.push_str("</section>");
    render_trials(&mut content, output, unit)?;
    Ok(report_page("QBT Search Report", &content, HEATMAP_STYLE))
}

fn render_slice(
    html: &mut String,
    slice: &Slice,
    x: &str,
    y: Option<&str>,
    unit: Unit<'_>,
    direction: SearchDirection,
) -> Result<()> {
    write!(
        html,
        "<div class=\"table-scroll\"><table class=\"heatmap\"><caption>X = {}",
        escape_html(x)
    )?;
    if let Some(y) = y {
        write!(html, " · Y = {}", escape_html(y))?;
    }
    for (id, value) in &slice.fixed {
        write!(html, " · {} = {}", escape_html(id), value_label(value))?;
    }
    html.push_str("</caption><thead><tr>");
    if y.is_some() {
        html.push_str("<td></td>");
    }
    for value in &slice.x {
        write!(html, "<th scope=\"col\">{}</th>", value_label(value))?;
    }
    html.push_str("</tr></thead><tbody>");
    let limits = score_limits(slice);
    for (row, cells) in slice.cells.iter().enumerate() {
        html.push_str("<tr>");
        if y.is_some() {
            write!(
                html,
                "<th scope=\"row\">{}</th>",
                value_label(&slice.y[row])
            )?;
        }
        for cell in cells {
            render_cell(html, cell, unit, limits, direction)?;
        }
        html.push_str("</tr>");
    }
    html.push_str("</tbody></table></div>");
    Ok(())
}

fn value_label(value: &Value) -> String {
    match value.as_str() {
        Some(text) => escape_html(text),
        None => escape_html(&value.to_string()),
    }
}

fn score_limits(slice: &Slice) -> Option<(f64, f64)> {
    slice
        .cells
        .iter()
        .flatten()
        .filter_map(|cell| match cell {
            Cell::Score { score, .. } => Some(*score),
            _ => None,
        })
        .fold(None, |limits, score| {
            Some(limits.map_or((score, score), |(min, max)| {
                (min.min(score), max.max(score))
            }))
        })
}

fn render_cell(
    html: &mut String,
    cell: &Cell,
    unit: Unit<'_>,
    limits: Option<(f64, f64)>,
    direction: SearchDirection,
) -> Result<()> {
    match cell {
        Cell::NotSampled => {
            html.push_str("<td class=\"cell-missing\" title=\"not sampled\">—</td>")
        }
        Cell::Failed { trial, error } => write!(
            html,
            "<td class=\"cell-failed\" data-trial-id=\"{trial}\" title=\"{}\"><a href=\"#trial-{trial}\">failed</a></td>",
            escape_html(error),
        )?,
        Cell::Undefined { trial } => write!(
            html,
            "<td class=\"cell-undefined\" data-trial-id=\"{trial}\" data-score=\"null\"><a href=\"#trial-{trial}\">undefined</a></td>",
        )?,
        Cell::Score { trial, score } => {
            let color = score_color(*score, limits, direction);
            let score_json = serde_json::to_string(score)?;
            write!(
                html,
                "<td class=\"cell-score\" data-trial-id=\"{trial}\" data-score=\"{score_json}\"{color}><a href=\"#trial-{trial}\">{}</a></td>",
                escape_html(&unit.format(*score)),
            )?;
        }
    }
    Ok(())
}

fn score_color(score: f64, limits: Option<(f64, f64)>, direction: SearchDirection) -> String {
    let Some((min, max)) = limits.filter(|(min, max)| min < max) else {
        return String::new();
    };
    let span = max - min;
    let fraction = if span.is_finite() {
        (score - min) / span
    } else {
        (score * 0.5 - min * 0.5) / (max * 0.5 - min * 0.5)
    };
    let better = match direction {
        SearchDirection::Maximize => fraction,
        SearchDirection::Minimize => 1.0 - fraction,
    };
    let [red, green, blue] = [(254.0, 187.0), (226.0, 247.0), (226.0, 208.0)]
        .map(|(low, high)| low + (high - low) * better);
    format!(" style=\"background:rgb({red:.0},{green:.0},{blue:.0})\"")
}

fn render_trials(html: &mut String, output: &SearchOutput, unit: Unit<'_>) -> Result<()> {
    html.push_str(
        "<section class=\"report-section\"><h2>Trials</h2><div class=\"table-scroll\"><table class=\"trials\">\
         <thead><tr><th scope=\"col\">Trial</th><th scope=\"col\">Parameters</th><th scope=\"col\">Score</th>\
         <th scope=\"col\">Error</th><th scope=\"col\">Effective strategy</th></tr></thead><tbody>",
    );
    for trial in &output.outcome.trials {
        let id = trial.id;
        let best = if Some(id) == output.outcome.best {
            " class=\"best\""
        } else {
            ""
        };
        let parameters = escape_html(&serde_json::to_string(&trial.parameters)?);
        let strategy = escape_html(&serde_json::to_string(&trial.strategy)?);
        let score = match Cell::from(trial) {
            Cell::Score { score, .. } => unit.format(score),
            Cell::Failed { .. } => "failed".to_owned(),
            _ => "undefined".to_owned(),
        };
        write!(
            html,
            "<tr id=\"trial-{id}\"{best}><th scope=\"row\">{id}</th><td><code>{parameters}</code></td>\
             <td>{}</td><td>{}</td><td><code>{strategy}</code></td></tr>",
            escape_html(&score),
            escape_html(trial.error.as_deref().unwrap_or("—")),
        )?;
    }
    html.push_str("</tbody></table></div></section>");
    Ok(())
}
