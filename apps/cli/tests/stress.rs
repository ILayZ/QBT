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

#[test]
fn non_hourly_stress_sizes_vol_adjusted_buys_and_accepts_one_hour_dip() -> Result<()> {
    let dir = TestDir::new()?;
    let prices = fs::read_to_string(dir.0.join("prices.csv"))?;
    let quarter_hours = prices
        .lines()
        .enumerate()
        .map(|(i, line)| {
            if i == 0 {
                line.to_owned()
            } else {
                let (_, values) = line.split_once(',').unwrap();
                let minute = (i - 1) * 15;
                format!(
                    "2024-01-01T{:02}:{:02}:00Z,{values}",
                    minute / 60,
                    minute % 60
                )
            }
        })
        .collect::<Vec<_>>()
        .join("\n");
    fs::write(dir.0.join("quarter.csv"), quarter_hours)?;
    let daily = prices
        .lines()
        .enumerate()
        .map(|(i, line)| {
            if i == 0 {
                line.to_owned()
            } else {
                let (_, values) = line.split_once(',').unwrap();
                format!("2024-01-{i:02}T00:00:00Z,{values}")
            }
        })
        .collect::<Vec<_>>()
        .join("\n");
    fs::write(dir.0.join("daily.csv"), daily)?;

    for (timeframe, input, amount_per_bar) in [
        ("15m", "quarter.csv", 1.0),
        ("1h", "prices.csv", 4.0),
        ("1d", "daily.csv", 96.0),
    ] {
        let s = json!({
            "version": 1, "strategy": "VolAdjustedDCA",
            "fixed": {"vol_lookback": 2, "vol_scale": 0.0},
            "config": {"timeframe": timeframe, "initial_capital": 1000, "trading_fee": 0.0, "slippage": 0.0},
            "budget": {"entry_amount": 96.0},
            "scenarios": [{"id": "neutral"}]
        });
        let name = format!("{timeframe}.json");
        let result = dir.run(input, &s, &name, &[])?;
        assert!(
            result.status.success(),
            "{timeframe}: {}",
            String::from_utf8_lossy(&result.stderr)
        );
        let out = dir.read(&name)?;
        // Volatility is available after two returns. Three signals then fill
        // at the next opens (120, 60 and 90), and the last close is 45.
        let expected = 1000.0 + amount_per_bar * (45.0 / 120.0 + 45.0 / 60.0 + 45.0 / 90.0 - 3.0);
        let actual = out["baseline"]["final_value"].as_f64().unwrap();
        assert!(
            (actual - expected).abs() < 1e-10,
            "{timeframe}: {actual} != {expected}"
        );
        assert_eq!(out["baseline"], out["scenarios"][0]["result"]);
    }

    let mut dip = spec();
    dip["strategy"] = json!("DipDCA");
    dip["config"]["timeframe"] = json!("15m");
    dip["fixed"]["dip_lookback"] = json!(1);
    let result = dir.run("quarter.csv", &dip, "dip.json", &[])?;
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    Ok(())
}
