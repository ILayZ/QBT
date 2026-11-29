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
            "--output",
            "first.html",
            "--report-data",
            "results.qbt.json",
            "--summary",
            "summary.json",
            "--equity",
            "equity.json",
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
        let report_data: Value = serde_json::from_str(&dir.read("results.qbt.json")?)?;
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
                ("Initial Capital", format!("${capital:.2}")),
                ("Final Value", format!("${final_equity:.2}")),
                ("Total Return", format!("{total_return:.2}%")),
            ] {
                assert!(section.contains(&format!("<b>{label}</b></td><td>{value}</td>")));
            }
        }

        if strategy == "all" {
            let equity: Value = serde_json::from_str(&dir.read("equity.json")?)?;
            let source_curves = equity["portfolios"]
                .as_array()
                .context("Expected exported equity curves")?;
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
            assert!(rendered.contains("<h2>Cash</h2>"));
            assert!(rendered.contains("<h2>Buy and hold</h2>"));
        } else {
            assert!(report_data["data"]["comparison"].is_null());
        }
    }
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
