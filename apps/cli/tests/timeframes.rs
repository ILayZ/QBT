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
            std::env::temp_dir().join(format!("qbt-timeframes-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        Ok(Self(path))
    }

    fn run(&self, args: &[&str]) -> Result<Vec<u8>> {
        let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .output()?;
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(output.stdout)
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn inspect_and_replay_quarter_hour_data() -> Result<()> {
    let dir = TestDir::new()?;
    let mut csv = String::from("timestamp,open,high,low,close,volume\n");
    for bar in 0..16 {
        writeln!(
            csv,
            "2024-01-01T{:02}:{:02}:00Z,100,100,100,100,1",
            bar / 4,
            bar % 4 * 15
        )?;
    }
    fs::write(dir.0.join("prices.csv"), csv)?;

    let metadata: Value = serde_json::from_slice(&dir.run(&[
        "inspect-dataset",
        "--input",
        "prices.csv",
        "--timeframe",
        "auto",
    ])?)?;
    assert_eq!(metadata["timeframe"], "15m");
    assert_eq!(metadata["row_count"], 16);

    dir.run(&[
        "run",
        "--input",
        "prices.csv",
        "--timeframe",
        "15m",
        "--dca-interval",
        "1",
        "--ledger",
        "run.csv",
        "--save-manifest",
        "m.json",
        "--output",
        "run.html",
    ])?;
    let manifest: Value = serde_json::from_slice(&fs::read(dir.0.join("m.json"))?)?;
    assert_eq!(manifest["spec"]["config"]["timeframe"], "15m");

    dir.run(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "m.json",
        "--ledger",
        "replay.csv",
        "--output",
        "replay.html",
    ])?;
    let run = fs::read(dir.0.join("run.csv"))?;
    assert!(std::str::from_utf8(&run)?.contains(",buy,filled,"));
    assert_eq!(run, fs::read(dir.0.join("replay.csv"))?);
    Ok(())
}
