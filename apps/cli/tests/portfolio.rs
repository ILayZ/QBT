use anyhow::Result;
use qbt_engine::data::PriceSeries;
use serde_json::{Value, json};
use std::fmt::Write as _;
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let dir =
            Self(std::env::temp_dir().join(format!("qbt-portfolio-{}-{now}", std::process::id())));
        fs::create_dir(&dir.0)?;
        fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../examples/portfolio.json"),
            dir.0.join("portfolio.json"),
        )?;
        for (symbol, jump) in [("btc", 0), ("eth", 25)] {
            let mut prices = String::from("timestamp,open,high,low,close,volume\n");
            for index in 0..300 {
                let day = index / 24 + 1;
                let hour = index % 24;
                let close = 100 + jump + index % 30;
                writeln!(
                    prices,
                    "2024-01-{day:02}T{hour:02}:00:00Z,100,400,1,{close},1000"
                )?;
            }
            dir.write(&format!("{symbol}.csv"), &prices)?;
        }
        Ok(dir)
    }

    fn write(&self, relative: &str, data: &str) -> Result<()> {
        fs::write(self.0.join(relative), data)?;
        Ok(())
    }

    fn read(&self, relative: &str) -> Result<String> {
        Ok(fs::read_to_string(self.0.join(relative))?)
    }

    fn json(&self, relative: &str) -> Result<Value> {
        Ok(serde_json::from_str(&self.read(relative)?)?)
    }

    fn run(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .output()?)
    }

    fn success(&self, args: &[&str]) -> Result<()> {
        let output = self.run(args)?;
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(())
    }

    fn fails(&self, args: &[&str], message: &str) -> Result<()> {
        let output = self.run(args)?;
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success() && stderr.contains(message),
            "{args:?}: {stderr}"
        );
        Ok(())
    }

    fn run_example(&self) -> Result<()> {
        self.success(&[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--output",
            "portfolio.html",
            "--ledger",
            "orders.csv",
            "--summary",
            "summary.json",
            "--equity",
            "equity.json",
            "--save-manifest",
            "manifest.json",
        ])
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn portfolio_manifest_replays_all_artifacts_and_names_the_modified_leg() -> Result<()> {
    let dir = Fixture::new()?;
    dir.run_example()?;
    let manifest = dir.json("manifest.json")?;
    assert_eq!(manifest["kind"], "portfolio");
    assert_eq!(manifest["version"], 1);
    assert_eq!(manifest["legs"][0]["symbol"], "BTC");
    assert_eq!(manifest["legs"][1]["quote_currency"], "USD");
    assert_eq!(
        manifest["legs"][1]["bars_xxh3_128"].as_str().unwrap().len(),
        32
    );

    PriceSeries::from_path(&dir.0.join("eth.csv"), "ETH".into())?
        .to_parquet(&dir.0.join("eth.parquet"))?;
    dir.success(&[
        "portfolio",
        "--manifest",
        "manifest.json",
        "--input",
        "ETH=eth.parquet",
        "--input",
        "BTC=btc.csv",
        "--output",
        "replay.html",
        "--ledger",
        "replay.csv",
        "--summary",
        "replay-summary.json",
        "--equity",
        "replay-equity.json",
    ])?;
    for (first, replay) in [
        ("orders.csv", "replay.csv"),
        ("portfolio.html", "replay.html"),
        ("summary.json", "replay-summary.json"),
        ("equity.json", "replay-equity.json"),
    ] {
        assert_eq!(dir.read(first)?, dir.read(replay)?);
    }
    let summary = dir.json("summary.json")?;
    assert_eq!(summary["portfolio"]["name"], "Portfolio");
    assert_eq!(summary["kind"], "portfolio");
    assert_eq!(summary["quote_currency"], "USD");
    assert_eq!(summary["legs"][0]["symbol"], "BTC");
    assert_eq!(summary["legs"][1]["symbol"], "ETH");
    assert_eq!(summary["daily_buy_limit_scope"], "per_leg");
    assert!(dir.read("orders.csv")?.starts_with(
        "symbol,strategy,signal_time,execution_time,side,status,price,quantity,fee,cash\n"
    ));
    let html = dir.read("portfolio.html")?;
    assert!(html.contains("<h2>Legs</h2>"));
    assert!(html.contains(
        "<tr><td><b>Daily buy limit scope</b></td><td>Per leg (legs share cash)</td></tr>"
    ));
    assert!(html.contains("<td>ETH</td><td>MomentumSMA</td>"));
    let final_quantity = summary["legs"][0]["final_quantity"].as_f64().unwrap();
    assert!(html.contains(&format!(
        "<td>BTC</td><td>DCA</td><td>{final_quantity:.8}</td>"
    )));

    dir.fails(
        &[
            "replay",
            "--manifest",
            "manifest.json",
            "--input",
            "btc.csv",
        ],
        "Use qbt portfolio --manifest",
    )?;
    let mut stale = manifest.clone();
    stale["executable_xxh3_128"] = json!("different-build");
    dir.write("stale.json", &stale.to_string())?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "stale.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
        ],
        "QBT build mismatch",
    )?;
    stale["extra"] = json!(true);
    dir.write("stale.json", &stale.to_string())?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "stale.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
        ],
        "unknown field",
    )?;
    let mut metadata_mismatch = manifest.clone();
    metadata_mismatch["legs"][1]["quote_currency"] = json!("EUR");
    dir.write("wrong-currency.json", &metadata_mismatch.to_string())?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "wrong-currency.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
        ],
        "Leg ETH: portfolio manifest quote currency does not match the spec",
    )?;

    let old = dir.read("eth.csv")?;
    let changed = old.replacen(",100,400", ",101,400", 1);
    assert_ne!(old, changed);
    dir.write("eth.csv", &changed)?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "manifest.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--output",
            "failure.html",
            "--ledger",
            "failure.csv",
        ],
        "Leg ETH: Dataset mismatch",
    )?;
    assert!(!dir.0.join("failure.html").exists());
    assert!(!dir.0.join("failure.csv").exists());
    Ok(())
}

#[test]
fn one_leg_matches_legacy_ledger_and_equity() -> Result<()> {
    let dir = Fixture::new()?;
    let mut spec = dir.json("portfolio.json")?;
    spec["legs"].as_array_mut().unwrap().truncate(1);
    dir.write("one.json", &spec.to_string())?;
    dir.success(&[
        "portfolio",
        "--spec",
        "one.json",
        "--input",
        "BTC=btc.csv",
        "--ledger",
        "one.csv",
        "--equity",
        "one-equity.json",
    ])?;
    dir.success(&[
        "run",
        "--strategy",
        "DCA",
        "--input",
        "btc.csv",
        "--ledger",
        "single.csv",
        "--equity",
        "single-equity.json",
    ])?;
    let legacy_rows = dir
        .read("one.csv")?
        .lines()
        .map(|line| line.split_once(',').unwrap().1.to_owned())
        .collect::<Vec<_>>();
    assert_eq!(
        legacy_rows,
        dir.read("single.csv")?.lines().collect::<Vec<_>>()
    );
    let one = dir.json("one-equity.json")?;
    let single = dir.json("single-equity.json")?;
    assert_eq!(one["timestamps"], single["timestamps"]);
    assert_eq!(one["equity"], single["portfolios"][0]["values"]);
    Ok(())
}

#[test]
fn validates_inputs_quote_currency_and_path_aliases() -> Result<()> {
    let dir = Fixture::new()?;
    for malformed in ["btc.csv", "=btc.csv", "BTC="] {
        dir.fails(
            &[
                "portfolio",
                "--spec",
                "portfolio.json",
                "--input",
                malformed,
            ],
            "Expected --input SYMBOL=PATH",
        )?;
    }
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
        ],
        "missing: ETH",
    )?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--input",
            "SOL=sol.csv",
        ],
        "extra: SOL",
    )?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "BTC=eth.csv",
        ],
        "Duplicate input symbol BTC",
    )?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--manifest",
            "manifest.json",
        ],
        "Specify exactly one of --spec or --manifest",
    )?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--ledger",
            "btc.csv",
        ],
        "Choose separate input and output paths",
    )?;
    let mut spec = dir.json("portfolio.json")?;
    spec["legs"][1]["quote_currency"] = json!("EUR");
    dir.write("mismatch.json", &spec.to_string())?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "mismatch.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--ledger",
            "unwritten.csv",
        ],
        "Leg quote currencies must match",
    )?;
    assert!(!dir.0.join("unwritten.csv").exists());
    Ok(())
}

#[test]
fn skip_mode_loads_missing_bars_and_preserves_union_clock() -> Result<()> {
    let dir = Fixture::new()?;
    let mut spec = dir.json("portfolio.json")?;
    spec["missing_bars"] = json!("skip");
    dir.write("skip.json", &spec.to_string())?;
    let data = dir.read("eth.csv")?;
    let with_gap = data
        .lines()
        .enumerate()
        .filter(|(index, _)| *index != 29)
        .map(|(_, line)| line)
        .collect::<Vec<_>>()
        .join("\n");
    dir.write("eth.csv", &with_gap)?;
    dir.success(&[
        "portfolio",
        "--spec",
        "skip.json",
        "--input",
        "BTC=btc.csv",
        "--input",
        "ETH=eth.csv",
        "--equity",
        "equity.json",
        "--save-manifest",
        "skip-manifest.json",
    ])?;
    let equity = dir.json("equity.json")?;
    assert_eq!(equity["timestamps"].as_array().unwrap().len(), 300);
    assert_eq!(equity["equity"].as_array().unwrap().len(), 300);

    dir.write(
        "eth.csv",
        &with_gap.replacen(",100,400,1,", ",100,99,1,", 1),
    )?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "skip-manifest.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
        ],
        "low and high must bound open and close",
    )?;
    Ok(())
}

#[test]
fn portfolio_redirects_single_run_manifest_to_replay() -> Result<()> {
    let dir = Fixture::new()?;
    dir.success(&[
        "run",
        "--strategy",
        "DCA",
        "--input",
        "btc.csv",
        "--save-manifest",
        "single.json",
    ])?;
    dir.fails(
        &[
            "portfolio",
            "--manifest",
            "single.json",
            "--input",
            "BTC=btc.csv",
        ],
        "Use qbt replay --manifest",
    )?;
    Ok(())
}

#[test]
fn portfolio_reports_unknown_quote_currency_as_null() -> Result<()> {
    let dir = Fixture::new()?;
    let mut spec = dir.json("portfolio.json")?;
    for leg in spec["legs"].as_array_mut().unwrap() {
        leg.as_object_mut().unwrap().remove("quote_currency");
    }
    dir.write("portfolio.json", &spec.to_string())?;
    dir.run_example()?;
    assert_eq!(
        dir.json("summary.json")?.get("quote_currency"),
        Some(&Value::Null)
    );
    Ok(())
}

#[test]
fn existing_manifest_is_not_replaced() -> Result<()> {
    let dir = Fixture::new()?;
    dir.write("existing.json", "original manifest")?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--output",
            "new.html",
            "--save-manifest",
            "existing.json",
        ],
        "Choose a new manifest path",
    )?;
    assert_eq!(dir.read("existing.json")?, "original manifest");
    assert!(!dir.0.join("new.html").exists());
    Ok(())
}

#[test]
fn failed_output_staging_preserves_existing_artifacts_and_cleans_up() -> Result<()> {
    let dir = Fixture::new()?;
    dir.write("orders.csv", "original ledger")?;
    fs::create_dir(dir.0.join("bad-equity"))?;
    dir.fails(
        &[
            "portfolio",
            "--spec",
            "portfolio.json",
            "--input",
            "BTC=btc.csv",
            "--input",
            "ETH=eth.csv",
            "--output",
            "new.html",
            "--ledger",
            "orders.csv",
            "--summary",
            "new.json",
            "--equity",
            "bad-equity",
        ],
        "Expected an output file",
    )?;
    assert_eq!(dir.read("orders.csv")?, "original ledger");
    assert!(!dir.0.join("new.html").exists());
    assert!(!dir.0.join("new.json").exists());
    for entry in fs::read_dir(&dir.0)? {
        assert!(
            !entry?
                .file_name()
                .to_string_lossy()
                .starts_with(".qbt-portfolio-")
        );
    }
    Ok(())
}

#[test]
fn portfolio_help_states_the_per_leg_daily_limit_scope() -> Result<()> {
    let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
        .args(["portfolio", "--help"])
        .output()?;
    let help = String::from_utf8_lossy(&output.stdout);
    assert!(output.status.success(), "{help}");
    // argh wraps long descriptions, so compare with whitespace collapsed.
    let flat = help.split_whitespace().collect::<Vec<_>>().join(" ");
    assert!(flat.contains("(per-leg scope, not account-wide)"), "{help}");
    Ok(())
}
