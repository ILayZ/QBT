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
