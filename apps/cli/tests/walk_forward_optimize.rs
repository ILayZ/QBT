use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let nonce = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("qbt-wf-opt-{}-{nonce}", std::process::id()));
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

    fn pass(&self, args: &[&str]) -> Result<()> {
        let result = self.qbt(args)?;
        ensure!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        Ok(())
    }

    fn put(&self, name: &str, data: &Value) -> Result<()> {
        Ok(fs::write(self.0.join(name), serde_json::to_vec(data)?)?)
    }

    fn read(&self, name: &str) -> Result<Vec<u8>> {
        Ok(fs::read(self.0.join(name))?)
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

const WALK: &[&str] = &[
    "walk-forward",
    "--input",
    "prices.csv",
    "--train",
    "1",
    "--test",
    "1",
    "--step",
    "1",
];

fn search() -> Value {
    json!({
        "version": 1,
        "strategy": "MomentumSMA",
        "space": [
            {"id": "lookback", "values": [10, 20]},
            {"id": "buy_threshold", "values": [0.0, 0.01]}
        ],
        "objective": {"metric": "total_return", "direction": "maximize"}
    })
}

#[test]
fn optimized_windows_replay_identically_and_publish_all_ordered_scores() -> Result<()> {
    let dir = TestDir::new()?;
    dir.put("search.json", &search())?;
    dir.pass(
        &[
            WALK,
            &[
                "--optimize",
                "search.json",
                "--param",
                "sell_threshold=0.02",
                "--capital",
                "1800",
                "--save-manifest",
                "m.json",
                "--summary",
                "s.json",
                "--output",
                "s.html",
                "--quote-currency",
                "EUR",
            ],
        ]
        .concat(),
    )?;
    dir.pass(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "m.json",
        "--summary",
        "r.json",
        "--output",
        "r.html",
    ])?;
    assert_eq!(dir.read("s.json")?, dir.read("r.json")?);
    assert_eq!(dir.read("s.html")?, dir.read("r.html")?);
    let summary: Value = serde_json::from_slice(&dir.read("s.json")?)?;
    assert_eq!(summary["mode"], "optimized");
    assert_eq!(summary["search"]["config"]["initial_capital"], 1800.0);
    assert_eq!(summary["search"]["fixed"]["sell_threshold"], 0.02);
    for fold in summary["windows"].as_array().unwrap() {
        let candidates = fold["candidates"].as_array().unwrap();
        assert_eq!(candidates.len(), 4);
        for (index, trial) in candidates.iter().enumerate() {
            assert_eq!(trial["id"], index);
            assert!(trial["score"].is_number() && trial["error"].is_null());
        }
        let id = fold["selected"]["trial"].as_u64().unwrap() as usize;
        assert_eq!(fold["selected"]["parameters"], candidates[id]["parameters"]);
    }
    assert!(String::from_utf8(dir.read("s.html")?)?.contains("<th>Selected parameters</th>"));
    Ok(())
}

#[test]
fn fixed_window_manifest_replays_without_optimized_fields() -> Result<()> {
    let dir = TestDir::new()?;
    dir.pass(
        &[
            WALK,
            &[
                "--summary",
                "fixed.json",
                "--output",
                "fixed.html",
                "--save-manifest",
                "fixed-manifest.json",
            ],
        ]
        .concat(),
    )?;
    dir.pass(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "fixed-manifest.json",
        "--summary",
        "replay.json",
        "--output",
        "replay.html",
    ])?;
    assert_eq!(dir.read("fixed.json")?, dir.read("replay.json")?);
    assert_eq!(dir.read("fixed.html")?, dir.read("replay.html")?);
    let summary: Value = serde_json::from_slice(&dir.read("fixed.json")?)?;
    let manifest: Value = serde_json::from_slice(&dir.read("fixed-manifest.json")?)?;
    assert!(summary.get("mode").is_none());
    assert!(manifest.get("optimize").is_none());
    assert!(summary["windows"][0].get("selected").is_none());
    Ok(())
}

#[test]
fn rejects_incompatible_optimization_specs_before_any_output() -> Result<()> {
    let dir = TestDir::new()?;
    let mut spec = search();
    for (field, value, error) in [
        (
            "config",
            json!(null),
            "Set capital, fees and budgets with walk-forward flags",
        ),
        (
            "budget",
            json!({}),
            "Set capital, fees and budgets with walk-forward flags",
        ),
        (
            "strategy",
            json!("DCA"),
            "Search spec strategy must equal --strategy",
        ),
    ] {
        let previous = spec
            .as_object_mut()
            .unwrap()
            .insert(field.to_owned(), value);
        dir.put("search.json", &spec)?;
        let result = dir.qbt(
            &[
                WALK,
                &[
                    "--optimize",
                    "search.json",
                    "--output",
                    "run.html",
                    "--save-manifest",
                    "m.json",
                ],
            ]
            .concat(),
        )?;
        assert!(!result.status.success());
        assert!(String::from_utf8(result.stderr)?.contains(error));
        assert!(!dir.0.join("run.html").exists());
        assert!(!dir.0.join("m.json").exists());
        if let Some(value) = previous {
            spec[field] = value;
        } else {
            spec.as_object_mut().unwrap().remove(field);
        }
    }
    let result = dir.qbt(
        &[
            WALK,
            &["--strategy", "@missing.json", "--optimize", "search.json"],
        ]
        .concat(),
    )?;
    assert!(!result.status.success());
    assert!(
        String::from_utf8(result.stderr)?.contains("--optimize requires a built-in --strategy")
    );
    Ok(())
}

#[test]
fn explicit_dca_interval_controls_optimized_orders_and_survives_replay() -> Result<()> {
    let dir = TestDir::new()?;
    let mut spec = json!({
        "version": 1,
        "strategy": "DCA",
        "fixed": {"dca_interval": 36},
        "space": [{"id": "dca_amount", "values": [100]}],
        "objective": {"metric": "total_return", "direction": "maximize"}
    });
    dir.put("search.json", &spec)?;
    let args = ["--strategy", "DCA", "--dca-interval", "48"];
    dir.pass(
        &[
            WALK,
            &args,
            &[
                "--optimize",
                "search.json",
                "--save-manifest",
                "m.json",
                "--summary",
                "optimized.json",
                "--output",
                "optimized.html",
            ],
        ]
        .concat(),
    )?;
    dir.pass(
        &[
            WALK,
            &args,
            &[
                "--dca-amount",
                "100",
                "--summary",
                "fixed.json",
                "--output",
                "fixed.html",
            ],
        ]
        .concat(),
    )?;
    dir.pass(
        &[
            WALK,
            &[
                "--strategy",
                "DCA",
                "--dca-amount",
                "100",
                "--summary",
                "default.json",
                "--output",
                "default.html",
            ],
        ]
        .concat(),
    )?;
    dir.pass(&[
        "replay",
        "--input",
        "prices.csv",
        "--manifest",
        "m.json",
        "--summary",
        "replay.json",
        "--output",
        "replay.html",
    ])?;
    assert_eq!(dir.read("optimized.json")?, dir.read("replay.json")?);
    assert_eq!(dir.read("optimized.html")?, dir.read("replay.html")?);

    let optimized: Value = serde_json::from_slice(&dir.read("optimized.json")?)?;
    let fixed: Value = serde_json::from_slice(&dir.read("fixed.json")?)?;
    let default: Value = serde_json::from_slice(&dir.read("default.json")?)?;
    assert_eq!(optimized["search"]["fixed"]["dca_interval"], 48);
    let folds = optimized["windows"].as_array().unwrap();
    assert!(!folds.is_empty());
    for (i, fold) in folds.iter().enumerate() {
        assert_eq!(fold["selected"]["parameters"]["dca_interval"], 48);
        assert_eq!(
            fold["executed_orders"],
            fixed["windows"][i]["executed_orders"]
        );
        assert_eq!(fold["final_equity"], fixed["windows"][i]["final_equity"]);
        assert_ne!(
            fold["executed_orders"],
            default["windows"][i]["executed_orders"]
        );
    }

    spec["fixed"] = json!({});
    spec["space"] = json!([{"id": "dca_interval", "values": [24,48]}]);
    dir.put("search.json", &spec)?;
    let result = dir.qbt(
        &[
            WALK,
            &args,
            &["--optimize", "search.json", "--output", "conflict.html"],
        ]
        .concat(),
    )?;
    assert!(!result.status.success());
    assert!(
        String::from_utf8_lossy(&result.stderr)
            .contains("override 'dca_interval' conflicts with a search dimension")
    );
    assert!(!dir.0.join("conflict.html").exists());
    // Unspecified CLI defaults must not conflict with a dimension.
    dir.pass(
        &[
            WALK,
            &[
                "--strategy",
                "DCA",
                "--optimize",
                "search.json",
                "--output",
                "no-conflict.html",
            ],
        ]
        .concat(),
    )?;
    Ok(())
}
