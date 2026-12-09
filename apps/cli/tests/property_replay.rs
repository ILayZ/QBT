use proptest::prelude::*;
use proptest::test_runner::{FileFailurePersistence, RngSeed, TestCaseResult};
use qbt_engine::backtest::{ExecutionPolicy, MinNotionalScope, Remainder};
use std::fmt::Write as _;
use std::fs;
use std::io;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

fn case_error(error: impl std::fmt::Display) -> TestCaseError {
    TestCaseError::fail(error.to_string())
}

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> io::Result<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        loop {
            let suffix = NEXT.fetch_add(1, Ordering::Relaxed);
            let name = format!("qbt-property-replay-{}-{suffix}", std::process::id());
            let path = std::env::temp_dir().join(name);
            match fs::create_dir(&path) {
                Ok(()) => return Ok(Self(path)),
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                Err(error) => return Err(error),
            }
        }
    }

    fn run(&self, args: &[&str]) -> TestCaseResult {
        let output = Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .env_remove("QBT_PROGRESS_FILE")
            .output()
            .map_err(case_error)?;
        prop_assert!(
            output.status.success(),
            "{:?} failed: {}",
            args,
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(())
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn check_replay(
    bars: &[(u32, u32, u32)],
    amount: u32,
    fee_bps: u32,
    slippage_bps: u32,
    daily_limit: u32,
    execution: &ExecutionPolicy,
) -> TestCaseResult {
    let dir = TempDir::new().map_err(case_error)?;
    let mut csv = String::from("timestamp,open,high,low,close,volume\n");
    for (i, &(open, close, volume)) in bars.iter().enumerate() {
        let timestamp = format!("2024-01-{:02}T{:02}:00:00Z", 1 + i / 24, i % 24);
        // Put enough liquidity on the first *signal* bar to guarantee a real fill.
        let volume = if i == 0 { volume.max(100) } else { volume };
        writeln!(
            csv,
            "{timestamp},{open},{},{},{close},{volume}",
            open.max(close),
            open.min(close)
        )
        .unwrap();
    }
    fs::write(dir.0.join("bars.csv"), csv).map_err(case_error)?;

    let execution_json = serde_json::to_string(execution).map_err(case_error)?;
    dir.run(&[
        "run",
        "--input",
        "bars.csv",
        "--strategy",
        "DCA",
        "--dca-interval",
        "1",
        "--dca-amount",
        &amount.to_string(),
        "--fee",
        &(f64::from(fee_bps) / 10_000.0).to_string(),
        "--slippage",
        &(f64::from(slippage_bps) / 10_000.0).to_string(),
        "--daily-limit",
        &daily_limit.to_string(),
        "--execution",
        &execution_json,
        "--limit-includes-fees",
        "--ledger",
        "run.csv",
        "--output",
        "run.html",
        "--save-manifest",
        "run.json",
    ])?;
    dir.run(&[
        "replay",
        "--input",
        "bars.csv",
        "--manifest",
        "run.json",
        "--ledger",
        "replay.csv",
        "--output",
        "replay.html",
    ])?;
    let original = fs::read(dir.0.join("run.csv")).map_err(case_error)?;
    let replayed = fs::read(dir.0.join("replay.csv")).map_err(case_error)?;
    prop_assert!(
        original
            .windows(b",buy,filled,".len())
            .any(|fields| fields == b",buy,filled,"),
        "fixture should produce a fill, not just matching headers"
    );
    prop_assert!(original == replayed, "run/replay ledger bytes differ");
    Ok(())
}

proptest! {
    #![proptest_config({
        let config = ProptestConfig::default();
        ProptestConfig {
            // Each case launches the CLI twice and hashes the executable.
            cases: config.cases.min(if cfg!(debug_assertions) { 8 } else { 32 }),
            rng_seed: match config.rng_seed {
                RngSeed::Random => RngSeed::Fixed(0x0005_1425_5235),
                fixed => fixed,
            },
            failure_persistence: Some(Box::new(FileFailurePersistence::Direct(concat!(
                env!("CARGO_MANIFEST_DIR"), "/proptest-regressions/property_replay.txt"
            )))),
            ..config
        }
    })]
    #[test]
    fn manifest_replay_reproduces_generated_order_ledgers(
        bars in prop::collection::vec((50..151_u32, 50..151_u32, 0..15_u32), 26..50),
        amount in 10..120_u32,
        fee_bps in 0..150_u32,
        slippage_bps in 0..120_u32,
        daily_limit in 20..200_u32,
        policy in 0..5_u32,
    ) {
        let execution = match policy {
            0 => ExecutionPolicy::NextOpen,
            _ => ExecutionPolicy::VolumeCapped {
                version: 1 + (policy - 1) / 2,
                participation: 0.1,
                remainder: if policy.is_multiple_of(2) {
                    Remainder::Carry { max_bars: 3 }
                } else {
                    Remainder::Cancel
                },
                min_notional_scope: MinNotionalScope::Order,
            },
        };
        check_replay(&bars, amount, fee_bps, slippage_bps, daily_limit, &execution)?;
    }
}
