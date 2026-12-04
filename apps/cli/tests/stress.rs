use anyhow::Result;
use serde_json::{Value, json};
use std::{
    fs,
    path::PathBuf,
    process::{Command, Output},
    time::{SystemTime, UNIX_EPOCH},
};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("qbt-stress-{}-{now}", std::process::id()));
        fs::create_dir(&path)?;
        let prices = "timestamp,open,high,low,close,volume\n\
            2024-01-01T00:00:00Z,100,102,98,100,100\n\
            2024-01-01T01:00:00Z,100,102,78,80,100\n\
            2024-01-01T02:00:00Z,80,122,78,120,100\n\
            2024-01-01T03:00:00Z,120,122,58,60,100\n\
            2024-01-01T04:00:00Z,60,92,58,90,100\n\
            2024-01-01T05:00:00Z,90,92,43,45,100\n";
        fs::write(path.join("prices.csv"), prices)?;
        fs::write(
            path.join("short.csv"),
            prices.lines().take(3).collect::<Vec<_>>().join("\n"),
        )?;
        Ok(Self(path))
    }

    fn run(&self, input: &str, spec: &Value, out: &str, other: &[&str]) -> Result<Output> {
        fs::write(self.0.join("spec.json"), serde_json::to_vec(spec)?)?;
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args([
                "stress",
                "--input",
                input,
                "--spec",
                "spec.json",
                "--output",
                out,
            ])
            .args(other)
            .current_dir(&self.0)
            .output()?)
    }

    fn read(&self, name: &str) -> Result<Value> {
        Ok(serde_json::from_slice(&fs::read(self.0.join(name))?)?)
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn spec() -> Value {
    json!({
        "version": 1, "strategy": "DCA", "fixed": {}, "config": {}, "budget": {},
        "scenarios": [
            {"id": "neutral"},
            {"id": "double_fees", "fee_multiplier": 2.0},
            {"id": "resample","bootstrap":{"block_bars":2,"samples":8,"seed":42}}
        ]
    })
}

#[test]
fn stress_cli_is_reproducible_and_renders_html() -> Result<()> {
    let dir = TestDir::new()?;
    let mut spec = spec();
    for (out, opts) in [
        (
            "serial.json",
            &["--workers", "1", "--report", "stress.html"][..],
        ),
        ("parallel.json", &["--workers", "4"][..]),
    ] {
        let r = dir.run("prices.csv", &spec, out, opts)?;
        assert!(r.status.success(), "{}", String::from_utf8_lossy(&r.stderr));
    }
    let original = fs::read(dir.0.join("serial.json"))?;
    assert_eq!(original, fs::read(dir.0.join("parallel.json"))?);
    let dst = dir.read("serial.json")?;
    assert_eq!(dst["version"], 1);
    assert_eq!(dst["dataset"]["rows"], 6);
    assert_eq!(dst["executable_xxh3_128"].as_str().unwrap().len(), 32);
    assert_eq!(dst["quantile_convention"], "nearest-rank");
    assert_eq!(dst["baseline"], dst["scenarios"][0]["result"]);
    assert_ne!(dst["baseline"], dst["scenarios"][1]["result"]);
    let samples = dst["scenarios"][2]["samples"].as_array().unwrap();
    assert_eq!(samples.len(), 8);
    for (i, s) in samples.iter().enumerate() {
        assert_eq!(s["sample"], i);
        assert!(s["error"].is_null());
    }
    let html = fs::read_to_string(dir.0.join("stress.html"))?;
    for text in [
        "Reference baseline",
        "nearest-rank",
        "resample",
        "N/A",
        "Block bars: 2",
        "Seed: 42",
        "P95",
    ] {
        assert!(html.contains(text), "{text}");
    }
    spec["scenarios"][2]["bootstrap"]["seed"] = 43.into();
    assert!(
        dir.run("prices.csv", &spec, "different.json", &[])?
            .status
            .success()
    );
    assert_ne!(
        dst["scenarios"][2]["samples"],
        dir.read("different.json")?["scenarios"][2]["samples"]
    );
    assert!(
        !dir.run("prices.csv", &spec, "serial.json", &[])?
            .status
            .success()
    );
    assert_eq!(original, fs::read(dir.0.join("serial.json"))?);
    assert!(
        !dir.run(
            "prices.csv",
            &spec,
            "new.json",
            &["--report", "stress.html"]
        )?
        .status
        .success()
    );
    assert!(!dir.0.join("new.json").exists());
    Ok(())
}

#[test]
fn invalid_inputs_leave_no_outputs() -> Result<()> {
    let dir = TestDir::new()?;
    let mut variants = Vec::new();
    for (name, k, v) in [
        ("block0", "block_bars", 0),
        ("block6", "block_bars", 6),
        ("sample0", "samples", 0),
        ("samplemax", "samples", 10001),
    ] {
        let mut s = spec();
        s["scenarios"][2]["bootstrap"][k] = v.into();
        variants.push(("prices.csv", s, name, k));
    }
    variants.push(("short.csv", spec(), "short", "at least 3"));
    let mut fees = spec();
    fees["config"]["trading_fee"] = json!(0.5);
    variants.push(("prices.csv", fees, "fee", "shocked fee"));
    let mut ids = spec();
    ids["scenarios"][1]["id"] = json!("neutral");
    variants.push(("prices.csv", ids, "ids", "Duplicate scenario id"));
    let mut unknown = spec();
    unknown["budget"]["min_notoinel"] = json!(10);
    variants.push(("prices.csv", unknown, "unknown", "Unknown field"));
    for (input, s, name, needle) in variants {
        let outfile = format!("{name}.json");
        let html = format!("{name}.html");
        let r = dir.run(input, &s, &outfile, &["--report", &html])?;
        assert!(!r.status.success(), "{name}");
        let stderr = String::from_utf8_lossy(&r.stderr);
        assert!(stderr.contains(needle), "{name}: {stderr}");
        assert!(!dir.0.join(outfile).exists());
        assert!(!dir.0.join(html).exists());
    }
    Ok(())
}
