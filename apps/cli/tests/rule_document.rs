use anyhow::Result;
use serde_json::{Value, json};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

const CROSS: &str = include_str!("../../../examples/rules/sma-cross.json");

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path =
            std::env::temp_dir().join(format!("qbt-rule-document-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        let dir = Self(path);
        fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data/sample_btc_1h.csv"),
            dir.0.join("prices.csv"),
        )?;
        fs::write(dir.0.join("rule.json"), CROSS)?;
        Ok(dir)
    }

    fn run(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .args(["--input", "prices.csv"])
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
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn sma_cross_replays_after_removing_the_rule_file() -> Result<()> {
    let dir = TestDir::new()?;
    dir.successful(&[
        "run",
        "--strategy",
        "@rule.json",
        "--ledger",
        "orders.csv",
        "--save-manifest",
        "run.json",
    ])?;
    fs::remove_file(dir.0.join("rule.json"))?;
    dir.successful(&["replay", "--manifest", "run.json", "--ledger", "replay.csv"])?;
    let ledger = fs::read_to_string(dir.0.join("orders.csv"))?;
    assert!(ledger.lines().count() > 1);
    assert_eq!(ledger, fs::read_to_string(dir.0.join("replay.csv"))?);
    Ok(())
}

#[test]
fn walk_forward_summary_embeds_the_rule() -> Result<()> {
    let dir = TestDir::new()?;
    dir.successful(&[
        "walk-forward",
        "--strategy",
        "@rule.json",
        "--train",
        "1",
        "--test",
        "1",
        "--step",
        "1",
        "--summary",
        "windows.json",
    ])?;
    let summary: Value = serde_json::from_slice(&fs::read(dir.0.join("windows.json"))?)?;
    assert_eq!(summary["spec"]["strategies"][0]["Rule"]["name"], "SmaCross");
    Ok(())
}

#[test]
fn invalid_rule_documents_fail_before_manifest_creation() -> Result<()> {
    let dir = TestDir::new()?;
    for (pointer, replacement, expected) in [
        ("/entry/when/op", json!("xor"), "$: unknown variant `xor`"),
        (
            "/entry/when",
            json!({"op":"const","value":1}),
            "entry.when: expected bool, found number",
        ),
        (
            "/schema",
            json!("qbt.rule/2"),
            "schema: Unsupported rule schema",
        ),
    ] {
        let mut doc: Value = serde_json::from_str(CROSS)?;
        *doc.pointer_mut(pointer).unwrap() = replacement;
        fs::write(dir.0.join("rule.json"), serde_json::to_vec(&doc)?)?;
        let output = dir.run(&[
            "run",
            "--strategy",
            "@rule.json",
            "--manifest-only",
            "--save-manifest",
            "x.json",
        ])?;
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success());
        assert!(stderr.contains(expected), "{stderr}");
        assert!(!dir.0.join("x.json").exists());
    }
    Ok(())
}
