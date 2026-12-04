use serde_json::Value;
use std::path::Path;
use std::process::Command;

#[test]
fn cli_reports_no_lookahead_on_sample_for_builtins_and_rule_document() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    for strategy in [
        "DCA",
        "DipDCA",
        "MomentumSMA",
        "VolAdjustedDCA",
        "RegimeSwitch",
        "@examples/rules/close-above-open.json",
        "@examples/close-above-open.json",
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
            .current_dir(&root)
            .args([
                "check-lookahead",
                "--input",
                "data/sample_btc_1h.csv",
                "--strategy",
                strategy,
                "--capital",
                "1800",
                "--daily-limit",
                "10",
            ])
            .output()
            .expect("run check-lookahead");
        assert_eq!(
            output.status.code(),
            Some(0),
            "{strategy}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        let report: Value = serde_json::from_slice(&output.stdout).expect("JSON-only stdout");
        assert_eq!(report.get("divergence"), Some(&Value::Null), "{strategy}");
        assert!(report["comparisons"].as_u64().unwrap() > 0, "{strategy}");
        let checked = report["checked_prefixes"].as_array().unwrap();
        assert_eq!(checked[checked.len() - 2].as_u64(), Some(4319));
        assert_eq!(checked.last().unwrap().as_u64(), Some(4320));
    }
}

#[test]
fn cli_reports_zero_comparisons_as_inconclusive() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
        .current_dir(root)
        .args([
            "check-lookahead",
            "--input",
            "data/sample_btc_1h.csv",
            "--strategy",
            "DipDCA",
            "--dip-lookback",
            "4321",
        ])
        .output()
        .expect("run check-lookahead");
    assert_eq!(
        output.status.code(),
        Some(4),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("JSON-only stdout");
    assert_eq!(report["comparisons"], 0);
    assert_eq!(report["divergence"], Value::Null);
}
