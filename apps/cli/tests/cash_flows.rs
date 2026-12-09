use anyhow::Result;
use serde_json::Value;
use std::fmt::Write as _;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path =
            std::env::temp_dir().join(format!("qbt-cash-flows-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        Ok(Self(path))
    }

    fn run(&self, args: &[&str]) -> Result<()> {
        let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .output()?;
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(())
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn cash_flow_manifest_replays_without_source_csv() -> Result<()> {
    let dir = TestDir::new()?;
    let mut prices = String::from("timestamp,open,high,low,close,volume\n");
    for bar in 0..10 {
        writeln!(prices, "2024-01-01T{bar:02}:00:00Z,100,100,100,100,1")?;
    }
    fs::write(dir.0.join("prices.csv"), prices)?;
    fs::write(
        dir.0.join("flows.csv"),
        concat!(
            "timestamp,amount\n",
            "\"2024-01-01 04:00:00+01:00\",1000\n",
            "2024-01-01T05:00:00Z,-50\n",
            "2024-01-01T07:00:00Z,10\n",
        ),
    )?;

    dir.run(&[
        "run",
        "--input",
        "prices.csv",
        "--strategy",
        "DCA",
        "--capital",
        "1000",
        "--fee",
        "0",
        "--slippage",
        "0",
        "--cash-flows",
        "flows.csv",
        "--ledger",
        "orders.csv",
        "--summary",
        "summary.json",
        "--save-manifest",
        "manifest.json",
        "--output",
        "run.html",
    ])?;

    let manifest: Value = serde_json::from_slice(&fs::read(dir.0.join("manifest.json"))?)?;
    assert_eq!(
        manifest["spec"]["config"]["cash_flows"][0],
        serde_json::json!({"timestamp": "2024-01-01T03:00:00Z", "amount": 1000.0})
    );
    let summary: Value = serde_json::from_slice(&fs::read(dir.0.join("summary.json"))?)?;
    assert_eq!(
        summary["portfolios"][0]["cash_flows"],
        serde_json::json!({"deposits":1010.0,"withdrawals":50.0,"net_flow":960.0,"twr":0.0,"xirr":null})
    );
    let html = fs::read_to_string(dir.0.join("run.html"))?;
    assert!(html.contains("<td><b>Total Return (raw)</b>"));
    assert!(html.contains("<td><b>CAGR (raw)</b>"));
    assert!(html.contains("<td><b>TWR</b></td><td>0.00%</td>"), "{html}");
    assert!(html.contains("<td><b>XIRR</b></td><td>N/A</td>"), "{html}");

    fs::remove_file(dir.0.join("flows.csv"))?;
    dir.run(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "manifest.json",
        "--ledger",
        "replay.csv",
        "--output",
        "replay.html",
    ])?;
    let ledger = fs::read_to_string(dir.0.join("orders.csv"))?;
    assert_eq!(ledger.matches(",deposit,external,").count(), 2);
    assert_eq!(ledger.matches(",withdrawal,external,").count(), 1);
    assert_eq!(ledger, fs::read_to_string(dir.0.join("replay.csv"))?);
    Ok(())
}

#[test]
fn cash_flow_opening_gap_links_returns_and_pins_method_in_replay() -> Result<()> {
    let dir = TestDir::new()?;
    fs::write(
        dir.0.join("prices.csv"),
        concat!(
            "timestamp,open,high,low,close,volume\n",
            "2024-01-01T00:00:00Z,99,100,99,100,1000\n",
            "2024-01-01T01:00:00Z,100,100,100,100,1000\n",
            "2024-01-01T02:00:00Z,200,200,200,200,1000\n",
        ),
    )?;
    fs::write(
        dir.0.join("flows.csv"),
        "timestamp,amount\n2024-01-01T02:00:00Z,100\n",
    )?;
    fs::write(
        dir.0.join("rule.json"),
        include_str!("../../../examples/close-above-open.json"),
    )?;
    let read = |file: &str| fs::read(dir.0.join(file));
    let shared = [
        "run",
        "--input",
        "prices.csv",
        "--cash-flows",
        "flows.csv",
        "--capital",
        "100",
        "--strategy",
        "@rule.json",
        "--fee",
        "0",
        "--slippage",
        "0",
    ];
    for (name, flags, expected) in [
        ("v1", &[][..], 0.5),
        ("v2", &["--twr-method", "open-linked-v2"][..], 1.0),
    ] {
        let manifest = format!("{name}-manifest.json");
        let summary = format!("{name}-run.json");
        let ledger = format!("{name}-run.csv");
        let html = format!("{name}-run.html");
        let equity = format!("{name}-equity.json");
        let mut args = shared.to_vec();
        args.extend_from_slice(flags);
        args.extend_from_slice(&[
            "--save-manifest",
            &manifest,
            "--summary",
            &summary,
            "--ledger",
            &ledger,
            "--output",
            &html,
            "--equity",
            &equity,
        ]);
        dir.run(&args)?;
        let saved: Value = serde_json::from_slice(&read(&manifest)?)?;
        let report: Value = serde_json::from_slice(&read(&summary)?)?;
        let portfolio = &report["portfolios"][0];
        assert_eq!(portfolio["final_equity"], 300.0);
        let cash_flows = &portfolio["cash_flows"];
        assert_eq!(cash_flows["twr"], expected);
        if name == "v1" {
            assert!(saved["spec"]["config"].get("twr_method").is_none());
            assert!(cash_flows.get("twr_method").is_none());
            assert!(fs::read_to_string(dir.0.join(&html))?.contains("legacy-v1"));
        } else {
            assert_eq!(saved["spec"]["config"]["twr_method"], "open-linked-v2");
            assert_eq!(cash_flows["twr_method"], "open-linked-v2");
            assert!(fs::read_to_string(dir.0.join(&html))?.contains("open-linked-v2"));
        }
    }
    assert_eq!(read("v1-run.csv")?, read("v2-run.csv")?);
    assert_eq!(read("v1-equity.json")?, read("v2-equity.json")?);

    fs::remove_file(dir.0.join("flows.csv"))?;
    fs::remove_file(dir.0.join("rule.json"))?;
    for name in ["v1", "v2"] {
        let replay_summary = format!("{name}-replay.json");
        let replay_ledger = format!("{name}-replay.csv");
        let replay_html = format!("{name}-replay.html");
        dir.run(&[
            "replay",
            "--input",
            "prices.csv",
            "--manifest",
            &format!("{name}-manifest.json"),
            "--summary",
            &replay_summary,
            "--ledger",
            &replay_ledger,
            "--output",
            &replay_html,
        ])?;
        assert_eq!(read(&replay_summary)?, read(&format!("{name}-run.json"))?);
        assert_eq!(read(&replay_ledger)?, read(&format!("{name}-run.csv"))?);
        assert_eq!(read(&replay_html)?, read(&format!("{name}-run.html"))?);
    }
    Ok(())
}

#[test]
fn open_linked_walk_forward_replays_without_source_cash_flows() -> Result<()> {
    let dir = TestDir::new()?;
    let mut prices = String::from("timestamp,open,high,low,close,volume\n");
    for day in 0..60 {
        let (month, day_of_month) = if day < 31 {
            (1, day + 1)
        } else {
            (2, day - 30)
        };
        let price = if day < 32 { 100 } else { 200 };
        writeln!(
            prices,
            "2024-{month:02}-{day_of_month:02}T00:00:00Z,{price},{price},{price},{price},1000"
        )?;
    }
    fs::write(dir.0.join("prices.csv"), prices)?;
    fs::write(
        dir.0.join("flows.csv"),
        "timestamp,amount\n2024-02-02T00:00:00Z,100\n",
    )?;
    dir.run(&[
        "walk-forward",
        "--input",
        "prices.csv",
        "--timeframe",
        "1d",
        "--train",
        "1",
        "--test",
        "1",
        "--step",
        "1",
        "--strategy",
        "DCA",
        "--dca-amount",
        "100",
        "--dca-interval",
        "240",
        "--capital",
        "100",
        "--fee",
        "0",
        "--slippage",
        "0",
        "--cash-flows",
        "flows.csv",
        "--twr-method",
        "open-linked-v2",
        "--save-manifest",
        "manifest.json",
        "--summary",
        "summary.json",
        "--output",
        "run.html",
    ])?;
    let read = |file| fs::read(dir.0.join(file));
    let manifest: Value = serde_json::from_slice(&read("manifest.json")?)?;
    assert_eq!(manifest["spec"]["config"]["twr_method"], "open-linked-v2");
    let summary: Value = serde_json::from_slice(&read("summary.json")?)?;
    let metrics = &summary["windows"][0]["cash_flows"];
    assert_eq!(metrics["twr_method"], "open-linked-v2");
    assert_eq!(metrics["twr"], 1.0);
    fs::remove_file(dir.0.join("flows.csv"))?;
    dir.run(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "manifest.json",
        "--summary",
        "replay.json",
        "--output",
        "replay.html",
    ])?;
    assert_eq!(read("summary.json")?, read("replay.json")?);
    assert_eq!(read("run.html")?, read("replay.html")?);
    Ok(())
}

#[test]
fn open_linked_twr_requires_nonempty_cash_flows() -> Result<()> {
    let dir = TestDir::new()?;
    fs::write(dir.0.join("empty.csv"), "timestamp,amount\n")?;
    for subcommand in ["run", "walk-forward"] {
        for flows in [&[][..], &["--cash-flows", "empty.csv"][..]] {
            let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
                .args([
                    subcommand,
                    "--input",
                    "unused.csv",
                    "--strategy",
                    "DCA",
                    "--twr-method",
                    "open-linked-v2",
                ])
                .args(flows)
                .current_dir(&dir.0)
                .output()?;
            assert!(!output.status.success());
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(
                stderr.contains("requires a non-empty --cash-flows file"),
                "{stderr}"
            );
        }
    }
    Ok(())
}
