use anyhow::{Context, Result};
use serde_json::{Value, json};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path =
            std::env::temp_dir().join(format!("qbt-saved-report-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        let dir = Self(path);
        fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data/sample_btc_1h.csv"),
            dir.0.join("prices.csv"),
        )?;
        Ok(dir)
    }

    fn run(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .output()?)
    }

    fn successful(&self, args: &[&str]) -> Result<()> {
        let output = self.run(args)?;
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(())
    }

    fn read(&self, path: &str) -> Result<String> {
        Ok(fs::read_to_string(self.0.join(path))?)
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn cli_regenerates_single_and_comparison_reports_from_exported_data() -> Result<()> {
    for strategy in ["DCA", "all"] {
        let dir = TestDir::new()?;
        dir.successful(&[
            "run",
            "--input",
            "prices.csv",
            "--strategy",
            strategy,
            "--capital",
            "1800",
            "--order-amount",
            "10",
            "--daily-limit",
            "10",
            "--quote-currency",
            "EUR",
            "--output",
            "first.html",
            "--report-data",
            "results.qbt.json",
            "--summary",
            "summary.json",
            "--equity",
            "equity.json",
            "--ledger",
            "orders.csv",
            "--save-manifest",
            "run.json",
        ])?;
        dir.successful(&[
            "replay",
            "--input",
            "prices.csv",
            "--manifest",
            "run.json",
            "--output",
            "replay.html",
            "--report-data",
            "replay.qbt.json",
        ])?;
        assert_eq!(dir.read("results.qbt.json")?, dir.read("replay.qbt.json")?);

        fs::remove_file(dir.0.join("prices.csv"))?;
        fs::remove_file(dir.0.join("run.json"))?;
        dir.successful(&[
            "report",
            "--input",
            "results.qbt.json",
            "--output",
            "second.html",
        ])?;

        let original = dir.read("first.html")?;
        let rendered = dir.read("second.html")?;
        assert_eq!(original, rendered);

        let summary: Value = serde_json::from_str(&dir.read("summary.json")?)?;
        let currency = summary["quote_currency"]
            .as_str()
            .context("Expected currency")?;
        assert_eq!(currency, "EUR");
        assert!(!rendered.contains('$'));
        assert!(rendered.contains(&format!("Equity ({currency})")));
        let report_data: Value = serde_json::from_str(&dir.read("results.qbt.json")?)?;
        let equity: Value = serde_json::from_str(&dir.read("equity.json")?)?;
        let source_curves = equity["portfolios"]
            .as_array()
            .context("Expected exported equity curves")?;
        let ledger = dir.read("orders.csv")?;
        let portfolios = summary["portfolios"]
            .as_array()
            .context("Expected summary portfolios")?;
        for portfolio in portfolios {
            let name = portfolio["name"]
                .as_str()
                .context("Expected portfolio name")?;
            let section = rendered
                .split_once(&format!("<h2>{name}</h2>"))
                .context("Expected portfolio section")?
                .1
                .split_once("</table>")
                .context("Expected portfolio table")?
                .0;
            let capital = portfolio["initial_capital"]
                .as_f64()
                .context("Expected capital")?;
            let final_equity = portfolio["final_equity"]
                .as_f64()
                .context("Expected final equity")?;
            let total_return = portfolio["total_return"]
                .as_f64()
                .context("Expected return")?
                * 100.0;
            for (label, value) in [
                ("Strategy", name.to_owned()),
                ("Initial Capital", format!("{capital:.2} {currency}")),
                ("Final Value", format!("{final_equity:.2} {currency}")),
                ("Total Return", format!("{total_return:.2}%")),
                (
                    "Completed trades",
                    portfolio["completed_trades"].to_string(),
                ),
                ("Executed orders", portfolio["executed_orders"].to_string()),
            ] {
                assert!(section.contains(&format!("<b>{label}</b></td><td>{value}</td>")));
            }
            if name != "Cash" && name != "Buy and hold" {
                let filled = ledger
                    .lines()
                    .skip(1)
                    .filter(|line| {
                        let columns: Vec<_> = line.split(',').collect();
                        columns[0] == name && columns[4] == "filled"
                    })
                    .count();
                assert_eq!(portfolio["executed_orders"], filled);
                if name == "DCA" {
                    assert!(filled > 0);
                    assert_eq!(portfolio["completed_trades"], 0);
                }
            }
            if let Some(reserve) = portfolio["unspent_reserve"].as_f64() {
                assert!(section.contains(&format!(
                    "<b>Unspent reserve</b></td><td>{reserve:.2} {currency}</td>"
                )));
            }
        }

        if strategy == "all" {
            let saved_curves = report_data["data"]["comparison"]
                .as_array()
                .context("Expected saved comparison curves")?;
            assert_eq!(source_curves.len(), portfolios.len());
            assert_eq!(source_curves.len(), saved_curves.len());
            for (source, saved) in source_curves.iter().zip(saved_curves) {
                assert_eq!(source["name"], saved["name"]);
                assert_eq!(source["values"], saved["equity"]);
            }
            assert!(rendered.contains("<svg"));
            assert!(rendered.contains("<h2>Strategy comparison</h2>"));
            assert!(rendered.contains(&format!("vs DCA ({currency})")));
            let dca = portfolios
                .iter()
                .find(|p| p["name"] == "DCA")
                .context("Expected DCA")?;
            assert!(rendered.contains(&format!(
                "<tr><td>DCA</td><td>{:.2} {currency}</td><td>+0.00 {currency}</td>",
                dca["final_equity"].as_f64().unwrap()
            )));
            assert!(rendered.contains("<h2>Cash</h2>"));
            assert!(rendered.contains("<h2>Buy and hold</h2>"));
        } else {
            assert!(report_data["data"]["comparison"].is_null());
            assert_eq!(
                report_data["data"]["single_equity"],
                source_curves[0]["values"]
            );
            assert!(rendered.contains("<h2>Equity curve</h2><svg"));
            assert!(!rendered.contains("<script"));
        }
    }
    Ok(())
}

#[test]
fn walk_forward_report_matches_exported_windows() -> Result<()> {
    let dir = TestDir::new()?;
    dir.successful(&[
        "walk-forward",
        "--input",
        "prices.csv",
        "--strategy",
        "MomentumSMA",
        "--train",
        "1",
        "--test",
        "1",
        "--step",
        "1",
        "--output",
        "windows.html",
        "--summary",
        "windows.json",
    ])?;
    let summary: Value = serde_json::from_str(&dir.read("windows.json")?)?;
    let html = dir.read("windows.html")?;
    let windows = summary["windows"]
        .as_array()
        .context("Expected test windows")?;
    assert_eq!(windows.len(), 5);
    assert_eq!(html.matches("<h2>Window ").count(), windows.len());
    assert!(!html.contains('$'));
    for (index, window) in windows.iter().enumerate() {
        let strategy = window["strategy"].as_str().context("Expected strategy")?;
        let section = html
            .split_once(&format!("<h2>Window {} — {strategy}</h2>", index + 1))
            .context("Expected window heading")?
            .1
            .split_once("</table>")
            .context("Expected window metrics")?
            .0;
        let bounds = &window["bounds"];
        for (label, field) in [
            ("History start (UTC)", "history_start"),
            ("Test start (UTC, inclusive)", "test_start"),
            ("Test end (UTC, inclusive)", "test_last"),
        ] {
            let date = bounds[field].as_str().context("Expected UTC boundary")?;
            assert!(section.contains(&format!("<b>{label}</b></td><td>{date}</td>")));
        }
        for (label, field) in [
            ("Initial Capital", "initial_capital"),
            ("Final Value", "final_equity"),
        ] {
            let value = window[field].as_f64().context("Expected monetary amount")?;
            assert!(section.contains(&format!("<b>{label}</b></td><td>{value:.2} units</td>")));
        }
        let total_return = window["total_return"].as_f64().context("Expected return")? * 100.0;
        assert!(section.contains(&format!(
            "<b>Total Return</b></td><td>{total_return:.2}%</td>"
        )));
    }
    for (label, field) in [
        ("Mean window return", "mean_return"),
        ("Profitable windows", "positive_fraction"),
    ] {
        let value = summary[field].as_f64().context("Expected aggregate")? * 100.0;
        assert!(html.contains(&format!("<b>{label}</b></td><td>{value:.2}%</td>")));
    }
    Ok(())
}

#[test]
fn cli_renders_older_report_data_without_currency_or_equity() -> Result<()> {
    let dir = TestDir::new()?;
    fs::write(
        dir.0.join("legacy.json"),
        serde_json::to_vec(&json!({
            "kind": "qbt-report", "version": 1, "data": {
                "portfolios": [{"name": "DCA", "rows": [
                    ["Initial Capital", "$1800.00"], ["Final Value", "$1875.49"], ["Trades", "0"]
                ]}],
                "comparison": null
            }
        }))?,
    )?;
    dir.successful(&[
        "report",
        "--input",
        "legacy.json",
        "--output",
        "legacy.html",
    ])?;
    let html = dir.read("legacy.html")?;
    assert!(html.contains("<b>Initial Capital</b></td><td>1800.00 units</td>"));
    assert!(html.contains("<b>Final Value</b></td><td>1875.49 units</td>"));
    assert!(html.contains("<b>Completed trades</b></td><td>0</td>"));
    assert!(!html.contains("<svg"));
    Ok(())
}

#[test]
fn cli_rejects_other_exports_and_reports_the_export_command() -> Result<()> {
    let dir = TestDir::new()?;
    dir.successful(&[
        "run",
        "--input",
        "prices.csv",
        "--strategy",
        "DCA",
        "--output",
        "original.html",
        "--summary",
        "summary.json",
        "--equity",
        "equity.json",
        "--save-manifest",
        "run.json",
    ])?;
    dir.successful(&[
        "walk-forward",
        "--input",
        "prices.csv",
        "--strategy",
        "DCA",
        "--train",
        "1",
        "--test",
        "1",
        "--step",
        "1",
        "--output",
        "windows.html",
        "--summary",
        "windows.json",
    ])?;
    fs::write(
        dir.0.join("future.json"),
        serde_json::to_vec(
            &json!({"kind": "qbt-report", "version": 2, "data": {"future_schema": true}}),
        )?,
    )?;
    for input in [
        "summary.json",
        "equity.json",
        "run.json",
        "windows.json",
        "future.json",
    ] {
        let output = dir.run(&["report", "--input", input, "--output", "report.html"])?;
        assert!(!output.status.success(), "{input}");
        let error = String::from_utf8(output.stderr)?;
        assert!(
            error.contains("Required input is a QBT report-data JSON file"),
            "{error}"
        );
        assert!(
            error.contains("qbt run --input DATASET --report-data results.qbt.json"),
            "{error}"
        );
        assert!(
            error.contains("qbt report --input results.qbt.json"),
            "{error}"
        );
        if input == "future.json" {
            assert!(
                error.contains("Unsupported QBT report-data version 2"),
                "{error}"
            );
        }
        assert!(!dir.0.join("report.html").exists());
    }
    Ok(())
}

#[test]
fn volume_capped_run_saves_policy_and_replays_partial_fills() -> Result<()> {
    for version in [1, 2, 3] {
        assert_volume_capped_replay(version)?;
    }
    Ok(())
}

fn assert_volume_capped_replay(version: u32) -> Result<()> {
    let dir = TestDir::new()?;
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    fs::copy(
        root.join("examples/close-above-open.json"),
        dir.0.join("rule.json"),
    )?;
    fs::copy(
        root.join("data/thin-volume-hourly.csv"),
        dir.0.join("thin.csv"),
    )?;
    let policy = json!({"model":"volume_capped","version":version,"participation":0.5,"remainder":{"policy":"carry","max_bars":2}});
    dir.successful(&[
        "run",
        "--strategy",
        "@rule.json",
        "--input",
        "thin.csv",
        "--execution",
        &policy.to_string(),
        "--fee",
        "0",
        "--slippage",
        "0",
        "--ledger",
        "orders.csv",
        "--save-manifest",
        "run.json",
    ])?;
    let manifest: Value = serde_json::from_str(&dir.read("run.json")?)?;
    let saved_policy = &manifest["spec"]["config"]["execution"];
    assert_eq!(saved_policy["version"].as_u64(), Some(u64::from(version)));
    assert_eq!(saved_policy, &policy);
    let ledger = dir.read("orders.csv")?;
    assert_eq!(
        ledger,
        concat!(
            "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash\n",
            "CloseAboveOpen,2024-01-01T00:00:00+00:00,2024-01-01T01:00:00+00:00,buy,partial,10,2,0,9980\n",
            "CloseAboveOpen,2024-01-01T00:00:00+00:00,2024-01-01T02:00:00+00:00,buy,partial,10,1,0,9970\n",
            "CloseAboveOpen,2024-01-01T00:00:00+00:00,2024-01-01T03:00:00+00:00,buy,expired,10,0,0,9970\n",
        )
    );
    dir.successful(&[
        "replay",
        "--input",
        "thin.csv",
        "--manifest",
        "run.json",
        "--ledger",
        "replay.csv",
    ])?;
    assert_eq!(dir.read("replay.csv")?, ledger);
    Ok(())
}

#[test]
fn min_notional_scope_is_saved_and_replayed_for_the_issue_265_reproduction() -> Result<()> {
    let dir = TestDir::new()?;
    let mut bars = String::from("timestamp,open,high,low,close,volume\n");
    for (hour, open, close) in [(0, 99, 100), (1, 100, 100), (2, 200, 200)] {
        bars.push_str(&format!(
            "2024-01-01T{hour:02}:00:00Z,{open},{close},{open},{close},0.1\n"
        ));
    }
    fs::write(dir.0.join("bars.csv"), bars)?;
    fs::write(
        dir.0.join("rule.json"),
        include_str!("../../../examples/close-above-open.json"),
    )?;
    let header = "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash\n";
    for (scope, rows, fills) in [
        (
            None,
            concat!(
                "CloseAboveOpen,2024-01-01T00:00:00+00:00,2024-01-01T01:00:00+00:00,buy,partial,100,0.1,0,90\n",
                "CloseAboveOpen,2024-01-01T00:00:00+00:00,2024-01-01T02:00:00+00:00,buy,partial,200,0.1,0,70\n",
            ),
            2,
        ),
        (Some("fill"), "", 0),
    ] {
        let mut policy = json!({"model":"volume_capped","version":1,"participation":1,"remainder":{"policy":"carry","max_bars":2}});
        if let Some(scope) = scope {
            policy["min_notional_scope"] = json!(scope);
        }
        let name = scope.unwrap_or("order");
        let [orders, summary, manifest, replay] =
            ["orders.csv", "summary.json", "run.json", "replay.csv"].map(|f| format!("{name}-{f}"));
        dir.successful(&[
            "run",
            "--strategy",
            "@rule.json",
            "--input",
            "bars.csv",
            "--capital",
            "100",
            "--fee",
            "0",
            "--slippage",
            "0",
            "--min-notional",
            "25",
            "--execution",
            &policy.to_string(),
            "--ledger",
            &orders,
            "--summary",
            &summary,
            "--save-manifest",
            &manifest,
        ])?;
        let ledger = dir.read(&orders)?;
        assert_eq!(ledger, format!("{header}{rows}"), "{scope:?}");
        let totals: Value = serde_json::from_str(&dir.read(&summary)?)?;
        assert_eq!(totals["portfolios"][0]["executed_orders"], json!(fills));
        assert_eq!(totals["portfolios"][0]["below_minimum_buys"], json!(0));
        let saved: Value = serde_json::from_str(&dir.read(&manifest)?)?;
        let saved = &saved["spec"]["config"]["execution"];
        // The legacy order scope is implied by omission, so older manifests stay valid.
        assert_eq!(
            saved.get("min_notional_scope").and_then(Value::as_str),
            scope
        );
        dir.successful(&[
            "replay",
            "--input",
            "bars.csv",
            "--manifest",
            &manifest,
            "--ledger",
            &replay,
        ])?;
        assert_eq!(dir.read(&replay)?, ledger, "{scope:?}");
    }
    Ok(())
}

#[test]
fn next_open_fifo_v2_sells_tiny_positions_and_replays_its_ledger_and_report_data() -> Result<()> {
    let dir = TestDir::new()?;
    fs::write(
        dir.0.join("tiny.csv"),
        concat!(
            "timestamp,open,high,low,close,volume\n",
            "2024-01-01T00:00:00Z,4294967296,4294967297,4294967296,4294967297,1\n",
            "2024-01-01T01:00:00Z,4294967296,4294967296,4294967295,4294967295,1\n",
            "2024-01-01T02:00:00Z,8589934592,8589934592,8589934592,8589934592,1\n",
            "2024-01-01T03:00:00Z,8589934592,8589934592,8589934592,8589934592,1\n",
        ),
    )?;
    fs::write(
        dir.0.join("tiny-rule.json"),
        serde_json::to_string(&json!({
            "schema": "qbt.rule/1", "name": "Tiny", "revision": 1, "position": "single",
            "entry": {
                "when": {"op": "gt", "left": {"op": "field", "field": "close"},
                         "right": {"op": "field", "field": "open"}},
                "amount": 2
            },
            "exit": {
                "when": {"op": "lt", "left": {"op": "field", "field": "close"},
                         "right": {"op": "field", "field": "open"}}
            }
        }))?,
    )?;
    let header = "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash";
    for (model, expected) in [("next_open", 1_usize), ("next_open_v2", 2)] {
        let policy = json!({"model": model});
        dir.successful(&[
            "run",
            "--input",
            "tiny.csv",
            "--strategy",
            "@tiny-rule.json",
            "--capital",
            "100",
            "--fee",
            "0",
            "--slippage",
            "0",
            "--execution",
            &policy.to_string(),
            "--ledger",
            "orders.csv",
            "--report-data",
            "results.json",
            "--save-manifest",
            "run.json",
        ])?;
        let manifest: Value = serde_json::from_str(&dir.read("run.json")?)?;
        if model == "next_open" {
            // Historical default has no explicit policy in the manifest.
            assert!(manifest["spec"]["config"]["execution"].is_null());
        } else {
            assert_eq!(manifest["spec"]["config"]["execution"], policy);
        }
        let ledger = dir.read("orders.csv")?;
        assert_eq!(ledger.lines().next(), Some(header));
        let legs: Vec<_> = ledger
            .lines()
            .skip(1)
            .map(|row| row.split(',').collect::<Vec<_>>())
            .collect();
        assert_eq!(legs.len(), expected);
        let bought = legs[0][6].parse::<f64>()?;
        assert_eq!(bought, 2.0 / 4294967296.0);
        assert_eq!(&legs[0][3..6], &["buy", "filled", "4294967296"]);
        assert_eq!(legs[0][8].parse::<f64>()?, 98.0);
        if expected == 2 {
            assert_eq!(&legs[1][3..6], &["sell", "filled", "8589934592"]);
            assert_eq!(legs[1][6].parse::<f64>()?, bought);
            assert_eq!(legs[1][8].parse::<f64>()?, 102.0);
        }
        dir.successful(&[
            "replay",
            "--input",
            "tiny.csv",
            "--manifest",
            "run.json",
            "--ledger",
            "replay.csv",
            "--report-data",
            "replay.json",
        ])?;
        assert_eq!(dir.read("replay.csv")?, ledger);
        assert_eq!(dir.read("replay.json")?, dir.read("results.json")?);
        for generated in [
            "orders.csv",
            "results.json",
            "run.json",
            "replay.csv",
            "replay.json",
        ] {
            fs::remove_file(dir.0.join(generated))?;
        }
    }
    Ok(())
}
