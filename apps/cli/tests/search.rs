use anyhow::Result;
use serde_json::{Value, json};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("qbt-search-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data/sample_btc_1h.csv"),
            path.join("prices.csv"),
        )?;
        Ok(Self(path))
    }

    fn qbt(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .output()?)
    }

    fn write_spec(&self, name: &str, value: &Value) -> Result<()> {
        fs::write(self.0.join(name), serde_json::to_vec_pretty(value)?)?;
        Ok(())
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn momentum_spec(space: Value, method: Value, max_trials: usize) -> Value {
    json!({
        "version": 1,
        "strategy": "MomentumSMA",
        "fixed": {"sell_threshold": 0.01},
        "space": space,
        "method": method,
        "objective": {"metric": "sharpe_ratio", "direction": "maximize"},
        "max_trials": max_trials,
    })
}

#[test]
fn grid_trials_match_qbt_run_summary_metrics() -> Result<()> {
    let dir = TestDir::new()?;
    dir.write_spec(
        "grid.json",
        &momentum_spec(
            json!([
                {"id": "lookback", "values": [10, 20]},
                {"id": "buy_threshold", "values": [0.0, 0.01]}
            ]),
            json!({"grid": {}}),
            1_000,
        ),
    )?;
    let output = dir.qbt(&[
        "search",
        "--input",
        "prices.csv",
        "--spec",
        "grid.json",
        "--output",
        "search.json",
        "--workers",
        "2",
    ])?;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let search: Value = serde_json::from_slice(&fs::read(dir.0.join("search.json"))?)?;
    let trials = search["trials"].as_array().unwrap();
    assert_eq!(trials.len(), 4);
    let report = dir.qbt(&[
        "search-report",
        "--input",
        "search.json",
        "--output",
        "heatmap.html",
    ])?;
    assert!(
        report.status.success(),
        "{}",
        String::from_utf8_lossy(&report.stderr)
    );
    let html = fs::read_to_string(dir.0.join("heatmap.html"))?;
    assert_eq!(html.matches("data-trial-id=").count(), 4);
    assert!(html.contains(&format!(
        "<tr id=\"trial-{}\" class=\"best\">",
        search["best"]
    )));
    for trial in trials {
        let summary_path = format!("summary-{}.json", trial["id"].as_u64().unwrap());
        let report_path = format!("report-{}.html", trial["id"].as_u64().unwrap());
        let lookback = trial["parameters"]["lookback"]
            .as_u64()
            .unwrap()
            .to_string();
        let buy_threshold = trial["parameters"]["buy_threshold"]
            .as_f64()
            .unwrap()
            .to_string();
        let lookback_param = format!("lookback={lookback}");
        let threshold_param = format!("buy_threshold={buy_threshold}");
        let run = dir.qbt(&[
            "run",
            "--input",
            "prices.csv",
            "--strategy",
            "MomentumSMA",
            "--param",
            &lookback_param,
            "--param",
            &threshold_param,
            "--param",
            "sell_threshold=0.01",
            "--summary",
            &summary_path,
            "--output",
            &report_path,
        ])?;
        assert!(
            run.status.success(),
            "{}",
            String::from_utf8_lossy(&run.stderr)
        );
        let summary: Value = serde_json::from_slice(&fs::read(dir.0.join(summary_path))?)?;
        let portfolio = &summary["portfolios"][0];
        assert_eq!(trial["metrics"]["final_value"], portfolio["final_equity"]);
        assert_eq!(trial["metrics"]["total_return"], portfolio["total_return"]);
    }
    Ok(())
}

#[test]
fn random_output_is_identical_across_worker_counts() -> Result<()> {
    let dir = TestDir::new()?;
    dir.write_spec(
        "random.json",
        &momentum_spec(
            json!([
                {"id": "lookback", "values": [10, 20, 30, 40, 50]},
                {"id": "buy_threshold", "values": [0.0, 0.005, 0.01, 0.015]}
            ]),
            json!({"random": {"seed": 7, "samples": 5}}),
            1_000,
        ),
    )?;
    for workers in [1, 2, 4] {
        let output_name = format!("random-{workers}.json");
        let workers_arg = workers.to_string();
        let output = dir.qbt(&[
            "search",
            "--input",
            "prices.csv",
            "--spec",
            "random.json",
            "--output",
            &output_name,
            "--workers",
            &workers_arg,
        ])?;
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    let one = fs::read(dir.0.join("random-1.json"))?;
    assert_eq!(one, fs::read(dir.0.join("random-2.json"))?);
    assert_eq!(one, fs::read(dir.0.join("random-4.json"))?);
    Ok(())
}

#[test]
fn oversized_grid_fails_before_creating_output() -> Result<()> {
    let dir = TestDir::new()?;
    let lookbacks: Vec<_> = (2..202).collect();
    let thresholds: Vec<_> = (0..200).map(|value| value as f64 / 1000.0).collect();
    dir.write_spec(
        "large.json",
        &momentum_spec(
            json!([
                {"id": "lookback", "values": lookbacks},
                {"id": "buy_threshold", "values": thresholds}
            ]),
            json!({"grid": {}}),
            1_000,
        ),
    )?;
    let output = dir.qbt(&[
        "search",
        "--input",
        "prices.csv",
        "--spec",
        "large.json",
        "--output",
        "large-output.json",
    ])?;
    assert!(!output.status.success());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("40000 candidates"), "{stderr}");
    assert!(!dir.0.join("large-output.json").exists());
    Ok(())
}

#[test]
fn dca_entry_amount_matches_qbt_run_order_amount() -> Result<()> {
    let dir = TestDir::new()?;
    dir.write_spec(
        "dca.json",
        &json!({
            "version": 1,
            "strategy": "DCA",
            "budget": {"entry_amount": 37.0, "include_fees": false},
            "space": [{"id": "dca_interval", "values": [24]}],
            "objective": {"metric": "final_value", "direction": "maximize"},
        }),
    )?;
    let search = dir.qbt(&[
        "search",
        "--input",
        "prices.csv",
        "--spec",
        "dca.json",
        "--output",
        "search.json",
    ])?;
    assert!(
        search.status.success(),
        "{}",
        String::from_utf8_lossy(&search.stderr)
    );
    let run = dir.qbt(&[
        "run",
        "--input",
        "prices.csv",
        "--strategy",
        "DCA",
        "--dca-interval",
        "24",
        "--order-amount",
        "37",
        "--summary",
        "summary.json",
        "--output",
        "report.html",
    ])?;
    assert!(
        run.status.success(),
        "{}",
        String::from_utf8_lossy(&run.stderr)
    );
    let search: Value = serde_json::from_slice(&fs::read(dir.0.join("search.json"))?)?;
    let summary: Value = serde_json::from_slice(&fs::read(dir.0.join("summary.json"))?)?;
    assert_eq!(
        search["trials"][0]["metrics"]["final_value"],
        summary["portfolios"][0]["final_equity"],
    );
    Ok(())
}

#[test]
fn invalid_dip_lookback_is_rejected_before_output() -> Result<()> {
    let dir = TestDir::new()?;
    dir.write_spec(
        "dip.json",
        &json!({
            "version": 1,
            "strategy": "DipDCA",
            "space": [{"id": "dip_lookback", "values": [1, 24]}],
            "objective": {"metric": "final_value", "direction": "maximize"},
        }),
    )?;
    let output = dir.qbt(&[
        "search",
        "--input",
        "prices.csv",
        "--spec",
        "dip.json",
        "--output",
        "search.json",
    ])?;
    assert!(!output.status.success());
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("Parameter 'dip_lookback' must be at least 2"),
        "{stderr}"
    );
    assert!(!dir.0.join("search.json").exists());
    Ok(())
}

#[test]
fn quarter_hour_dip_search_runs_and_reports_fixed_lookback() -> Result<()> {
    let dir = TestDir::new()?;
    fs::write(
        dir.0.join("quarter-hour.csv"),
        concat!(
            "timestamp,open,high,low,close,volume\n",
            "2024-01-01T00:00:00Z,100,100,100,100,10\n",
            "2024-01-01T00:15:00Z,100,100,95,95,10\n",
            "2024-01-01T00:30:00Z,95,95,90,90,10\n",
            "2024-01-01T00:45:00Z,90,96,90,96,10\n",
        ),
    )?;
    let config = qbt_engine::backtest::BacktestConfig {
        timeframe: qbt_engine::data::Timeframe::M15,
        ..Default::default()
    };
    dir.write_spec(
        "dip.json",
        &json!({
            "version": 1,
            "strategy": "DipDCA",
            "config": config,
            "space": [
                {"id": "dip_percent", "values": [5, 10]},
                {"id": "dca_amount", "values": [10, 20]},
                {"id": "dip_lookback", "values": [1, 2]}
            ],
            "objective": {"metric": "final_value", "direction": "maximize"},
        }),
    )?;
    let input = [
        "search",
        "--input",
        "quarter-hour.csv",
        "--spec",
        "dip.json",
    ];
    let validated = dir.qbt(&[input.as_slice(), &["--validate-only"]].concat())?;
    assert!(
        validated.status.success(),
        "{}",
        String::from_utf8_lossy(&validated.stderr)
    );
    let progress = dir.0.join("progress.json");
    let result = Command::new(env!("CARGO_BIN_EXE_qbt"))
        .args(input)
        .args(["--output", "search.json", "--workers", "2"])
        .env("QBT_PROGRESS_FILE", &progress)
        .current_dir(&dir.0)
        .output()?;
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let search: Value = serde_json::from_slice(&fs::read(dir.0.join("search.json"))?)?;
    let trials = search["trials"].as_array().unwrap();
    assert_eq!(trials.len(), 8);
    assert!(
        trials.iter().all(|trial| {
            trial["error"].is_null() && trial["metrics"]["final_value"].is_number()
        })
    );
    let report = dir.qbt(&[
        "search-report",
        "--input",
        "search.json",
        "--output",
        "heatmap.html",
        "--fix",
        "dip_lookback=1",
    ])?;
    assert!(
        report.status.success(),
        "{}",
        String::from_utf8_lossy(&report.stderr)
    );
    let html = fs::read_to_string(dir.0.join("heatmap.html"))?;
    assert!(html.contains("dip_lookback = 1</caption>"));
    assert_eq!(html.matches("data-trial-id=").count(), 4);
    for trial in trials {
        let marker = format!("data-trial-id=\"{}\"", trial["id"]);
        assert_eq!(
            html.contains(&marker),
            trial["parameters"]["dip_lookback"] == 1
        );
    }
    let snapshot: Value = serde_json::from_slice(&fs::read(progress)?)?;
    assert_eq!(snapshot["stage"], "simulating");
    assert_eq!(
        snapshot["work"],
        json!({"unit":"trials", "completed":8, "total":8})
    );
    Ok(())
}
