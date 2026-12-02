use qbt_engine::search::{
    Objective, ParameterDomain, SearchDataset, SearchDirection, SearchMethod, SearchMetric,
    SearchOutcome, SearchOutput, SearchSpec, Trial, ValueRange,
};
use qbt_engine::strategy::Strategy;
use qbt_report::search::{Cell, heatmap, render_html};
use serde_json::{Value, json};

fn domain(id: &str, values: Value) -> ParameterDomain {
    ParameterDomain {
        id: id.into(),
        values: Some(values.as_array().unwrap().clone()),
        range: None,
    }
}

fn output(space: Vec<ParameterDomain>, trials: Vec<Trial>) -> SearchOutput {
    let best = trials
        .iter()
        .find(|trial| trial.score.is_some())
        .map(|trial| trial.id);
    SearchOutput {
        version: 1,
        spec: SearchSpec {
            version: 1,
            strategy: "MomentumSMA".into(),
            fixed: Default::default(),
            config: Default::default(),
            budget: Default::default(),
            space,
            method: SearchMethod::Random {
                seed: 7,
                samples: trials.len(),
            },
            objective: Objective {
                metric: SearchMetric::TotalReturn,
                direction: SearchDirection::Maximize,
            },
            max_trials: 1_000,
        },
        dataset: SearchDataset {
            bars_xxh3_128: "fixture".into(),
            rows: 1,
            start: Default::default(),
            end: Default::default(),
            quote_currency: None,
        },
        executable_xxh3_128: "fixture".into(),
        outcome: SearchOutcome {
            candidates: 20,
            ranking: trials.iter().map(|trial| trial.id).collect(),
            trials,
            best,
        },
    }
}

fn trial(id: usize, parameters: Value, score: Option<f64>, error: Option<&str>) -> Trial {
    Trial {
        id,
        parameters: serde_json::from_value(parameters).unwrap(),
        strategy: Some(Strategy::MomentumSMA {
            lookback: 20,
            buy_threshold: 0.1,
            sell_threshold: 0.01,
        }),
        score,
        metrics: None,
        error: error.map(str::to_owned),
    }
}

#[test]
fn sparse_search_preserves_unsampled_cells_and_trial_ids() {
    let sampled = [(3, 5), (1, 4), (2, 1), (4, 3), (2, 2)];
    let output = output(
        vec![
            domain("x", json!([1, 2, 3, 4])),
            domain("y", json!([1, 2, 3, 4, 5])),
        ],
        sampled
            .iter()
            .enumerate()
            .map(|(id, (x, y))| trial(id + 10, json!({"x": x, "y": y}), Some(id as f64), None))
            .collect(),
    );
    let model = heatmap(&output, "x", Some("y"), &[]).unwrap();
    let cells = &model.slices[0].cells;
    assert_eq!(
        cells
            .iter()
            .flatten()
            .filter(|cell| **cell == Cell::NotSampled)
            .count(),
        15
    );
    for (id, (x, y)) in sampled.into_iter().enumerate() {
        assert_eq!(
            cells[y - 1][x - 1],
            Cell::Score {
                trial: id + 10,
                score: id as f64
            }
        );
    }
}

#[test]
fn sorts_number_axes_and_preserves_string_domain_order() {
    let output = output(
        vec![
            domain("x", json!([30, 10, 20])),
            domain("y", json!(["Bull", "Bear"])),
        ],
        vec![trial(4, json!({"x": 30, "y": "Bull"}), Some(1.0), None)],
    );
    let model = heatmap(&output, "x", Some("y"), &[]).unwrap();
    let slice = &model.slices[0];
    assert_eq!(slice.x, vec![json!(10), json!(20), json!(30)]);
    assert_eq!(slice.y, vec![json!("Bull"), json!("Bear")]);
    assert_eq!(
        slice.cells[0][2],
        Cell::Score {
            trial: 4,
            score: 1.0
        }
    );
}

#[test]
fn renders_all_cell_states_and_escapes_errors() {
    let output = output(
        vec![domain("x", json!([1, 2, 3])), domain("y", json!([1, 2]))],
        vec![
            trial(
                0,
                json!({"x": 1, "y": 1}),
                None,
                Some("Bad \"<value>\" & 'input'"),
            ),
            trial(1, json!({"x": 2, "y": 1}), None, None),
            trial(2, json!({"x": 3, "y": 1}), Some(0.0), None),
            trial(3, json!({"x": 1, "y": 2}), Some(-0.15), None),
        ],
    );
    let html = render_html(&output, "x", Some("y"), &[]).unwrap();
    assert!(html.contains("<td class=\"cell-missing\" title=\"not sampled\">—</td>"));
    assert!(html.contains("<td class=\"cell-failed\" data-trial-id=\"0\" title=\"Bad &quot;&lt;value&gt;&quot; &amp; &#39;input&#39;\"><a href=\"#trial-0\">failed</a>"));
    assert!(html.contains("<td class=\"cell-undefined\" data-trial-id=\"1\" data-score=\"null\"><a href=\"#trial-1\">undefined</a>"));
    assert!(html.contains("<td class=\"cell-score\" data-trial-id=\"2\" data-score=\"0.0\""));
    assert!(html.contains("<a href=\"#trial-2\">0.00%</a>"));
    assert!(html.contains("<a href=\"#trial-3\">-15.00%</a>"));
    assert!(html.contains("<tr id=\"trial-2\" class=\"best\">"));
    assert!(html.contains("<code>{&quot;MomentumSMA&quot;:{&quot;lookback&quot;:20,"));
}

#[test]
fn score_attributes_match_saved_trial_ids_and_score_bits() {
    let scores = [f64::from_bits(0x3fefffffffffffff), -0.0, f64::MIN_POSITIVE];
    let output = output(
        vec![domain("x", json!([30, 20, 10]))],
        scores
            .into_iter()
            .zip([30, 20, 10])
            .enumerate()
            .map(|(id, (score, x))| trial(id + 4, json!({"x": x}), Some(score), None))
            .collect(),
    );
    let json = serde_json::to_string(&output).unwrap();
    let saved: Value = serde_json::from_str(&json).unwrap();
    let output: SearchOutput = serde_json::from_str(&json).unwrap();
    let html = render_html(&output, "x", None, &[]).unwrap();
    let cells = html
        .split("<td class=\"cell-score\" data-trial-id=\"")
        .skip(1);
    let mut matched = Vec::new();
    for cell in cells {
        let (id, cell) = cell.split_once('"').unwrap();
        let id = id.parse::<usize>().unwrap();
        let score = cell
            .strip_prefix(" data-score=\"")
            .unwrap()
            .split('"')
            .next()
            .unwrap();
        let score: f64 = serde_json::from_str(score).unwrap();
        let saved_trial = saved["trials"]
            .as_array()
            .unwrap()
            .iter()
            .find(|trial| trial["id"] == id)
            .unwrap();
        assert_eq!(
            score.to_bits(),
            saved_trial["score"].as_f64().unwrap().to_bits()
        );
        matched.push(id);
    }
    assert_eq!(matched, vec![6, 5, 4]);
    let model = heatmap(&output, "x", None, &[]).unwrap();
    assert!(model.slices[0].y.is_empty());
    assert_eq!(model.slices[0].cells.len(), 1);
}

#[test]
fn slices_unfixed_dimensions_in_declaration_order_and_limits_tables() {
    let mut output = output(
        vec![
            domain("x", json!([1, 2])),
            domain("y", json!([1, 2])),
            domain("z", json!([30, 10, 20])),
        ],
        vec![trial(4, json!({"x": 2, "y": 1, "z": 10}), Some(1.0), None)],
    );
    let model = heatmap(&output, "x", Some("y"), &[]).unwrap();
    assert_eq!(model.slices.len(), 3);
    for (slice, z) in model.slices.iter().zip([30, 10, 20]) {
        assert_eq!(slice.fixed, vec![("z".into(), json!(z))]);
    }
    assert_eq!(
        model.slices[1].cells[0][1],
        Cell::Score {
            trial: 4,
            score: 1.0
        }
    );
    let fixed = [("z".into(), json!(10.0))];
    let model = heatmap(&output, "x", Some("y"), &fixed).unwrap();
    assert_eq!(model.slices.len(), 1);
    assert_eq!(
        model.slices[0].cells[0][1],
        Cell::Score {
            trial: 4,
            score: 1.0
        }
    );
    let html = render_html(&output, "x", Some("y"), &fixed).unwrap();
    assert_eq!(html.matches("<table class=\"heatmap\">").count(), 1);
    assert!(
        heatmap(&output, "x", Some("y"), &[("z".into(), json!(40))])
            .unwrap_err()
            .to_string()
            .contains("outside the domain")
    );
    output.spec.space[2] = domain("z", json!((0..51).collect::<Vec<_>>()));
    assert_eq!(
        heatmap(&output, "x", Some("y"), &[])
            .unwrap_err()
            .to_string(),
        "Too many slices (51); fix more dimensions with --fix"
    );
}

#[test]
fn expands_integer_ranges_with_the_search_engine_rules() {
    let output = output(
        vec![ParameterDomain {
            id: "lookback".into(),
            values: None,
            range: Some(ValueRange {
                start: 10.0,
                stop: 30.0,
                step: 10.0,
            }),
        }],
        vec![trial(0, json!({"lookback": 20}), Some(1.0), None)],
    );
    let model = heatmap(&output, "lookback", None, &[]).unwrap();
    assert_eq!(model.slices[0].x, vec![json!(10), json!(20), json!(30)]);
    assert_eq!(
        model.slices[0].cells[0][1],
        Cell::Score {
            trial: 0,
            score: 1.0
        }
    );
}

#[test]
fn uses_currency_and_minimizing_direction_and_keeps_a_constant_slice_neutral() {
    let mut output = output(
        vec![domain("x", json!([1, 2]))],
        vec![
            trial(0, json!({"x": 1}), Some(1.25), None),
            trial(1, json!({"x": 2}), Some(3.0), None),
        ],
    );
    output.dataset.quote_currency = Some("USD".into());
    output.spec.objective = Objective {
        metric: SearchMetric::FinalValue,
        direction: SearchDirection::Minimize,
    };
    let html = render_html(&output, "x", None, &[]).unwrap();
    assert!(html.contains("Metric <strong>final_value</strong> · Unit <strong>USD</strong> · Direction <strong>minimize</strong>"));
    assert!(html.contains("data-score=\"1.25\" style=\"background:rgb(187,247,208)\"><a href=\"#trial-0\">1.25 USD</a>"));
    assert!(html.contains("data-score=\"3.0\" style=\"background:rgb(254,226,226)\""));
    output.outcome.trials[1].score = Some(1.25);
    output.dataset.quote_currency = None;
    let html = render_html(&output, "x", None, &[]).unwrap();
    assert!(html.contains("data-score=\"1.25\"><a href=\"#trial-0\">1.25</a>"));
    assert!(!html.contains("style=\"background:rgb("));
}

#[test]
fn matches_numeric_domain_and_trial_values_across_integer_and_float_representations() {
    let output = output(
        vec![domain("x", json!([0, 10])), domain("y", json!([1.0, 2.0]))],
        vec![
            trial(0, json!({"x": 10.0, "y": 1}), Some(0.5), None),
            trial(1, json!({"x": -0.0, "y": 2}), Some(0.25), None),
        ],
    );
    let model = heatmap(&output, "x", Some("y"), &[]).unwrap();
    let cells = &model.slices[0].cells;
    assert_eq!(
        cells[0][1],
        Cell::Score {
            trial: 0,
            score: 0.5
        }
    );
    assert_eq!(
        cells[1][0],
        Cell::Score {
            trial: 1,
            score: 0.25
        }
    );
}
