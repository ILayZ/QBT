use anyhow::Result;
use serde_json::Value;
use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
    process::{Command, Output},
    time::{SystemTime, UNIX_EPOCH},
};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let nonce = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let dir =
            Self(std::env::temp_dir().join(format!("qbt-paper-{}-{nonce}", std::process::id())));
        fs::create_dir(&dir.0)?;
        fs::copy(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../data/sample_btc_1h.csv"),
            dir.0.join("prices.csv"),
        )?;
        Ok(dir)
    }

    fn run(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
            .current_dir(&self.0)
            .env_remove("RUST_LOG")
            .output()?)
    }

    fn success(&self, args: &[&str]) -> Result<Output> {
        let result = self.run(args)?;
        assert!(
            result.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&result.stderr)
        );
        Ok(result)
    }

    fn paper(&self, session: &str, feed: &str, extra: &[&str]) -> Result<Value> {
        let mut args = vec!["paper", "--session", session, "--feed", feed];
        args.extend_from_slice(extra);
        let output = self.success(&args)?;
        assert_eq!(String::from_utf8_lossy(&output.stdout).lines().count(), 1);
        Ok(serde_json::from_slice(&output.stdout)?)
    }

    fn fail(&self, args: &[&str], message: &str) -> Result<()> {
        let output = self.run(args)?;
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success() && stderr.contains(message),
            "{stderr}"
        );
        Ok(())
    }

    fn read(&self, path: &str) -> Result<Vec<u8>> {
        Ok(fs::read(self.0.join(path))?)
    }

    fn append(&self, path: &str, row: &str) -> Result<()> {
        writeln!(
            OpenOptions::new().append(true).open(self.0.join(path))?,
            "{row}"
        )?;
        Ok(())
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn recorded_paper_ledger_matches_batch_and_resumes_after_uncheckpointed_rows() -> Result<()> {
    let dir = TestDir::new()?;
    dir.success(&[
        "run",
        "--strategy",
        "MomentumSMA",
        "--input",
        "prices.csv",
        "--ledger",
        "batch.csv",
    ])?;
    let full = dir.paper("full", "prices.csv", &["--strategy", "MomentumSMA"])?;
    assert_eq!(full["applied"], 4320);
    assert_eq!(full["duplicates"], 0);
    assert_eq!(full["bars"], 4320);
    assert_eq!(dir.read("full/orders.csv")?, dir.read("batch.csv")?);

    for session in ["resume", "crash"] {
        let first = dir.paper(
            session,
            "prices.csv",
            &[
                "--strategy",
                "MomentumSMA",
                "--max-bars",
                "2000",
                "--checkpoint-every",
                "113",
            ],
        )?;
        assert_eq!(first["applied"], 2000);
        if session == "crash" {
            let input = fs::read_to_string(dir.0.join("prices.csv"))?;
            dir.append("crash/bars.csv", input.lines().nth(2001).unwrap())?;
            dir.append("crash/orders.csv", "uncommitted,garbage")?;
            fs::write(
                dir.0.join("crash/session.json.tmp"),
                b"incomplete checkpoint",
            )?;
        }
        let rest = dir.paper(session, "prices.csv", &[])?;
        assert_eq!(rest["duplicates"], 1);
        assert_eq!(rest["applied"], 2320);
        for key in [
            "bars",
            "last_timestamp",
            "cash",
            "position_quantity",
            "equity",
        ] {
            assert_eq!(rest[key], full[key], "{key}");
        }
        for file in ["bars.csv", "orders.csv", "session.json"] {
            assert_eq!(
                dir.read(&format!("{session}/{file}"))?,
                dir.read(&format!("full/{file}"))?
            );
        }
    }
    Ok(())
}

#[test]
fn conflicting_bar_and_resume_flags_leave_the_checkpoint_untouched() -> Result<()> {
    let dir = TestDir::new()?;
    let input = fs::read_to_string(dir.0.join("prices.csv"))?;
    dir.paper("s", "prices.csv", &["--max-bars", "1"])?;
    let checkpoint = dir.read("s/session.json")?;
    let mut lines = input.lines();
    let header = lines.next().unwrap();
    let row = lines.next().unwrap().rsplit_once(',').unwrap().0;
    fs::write(dir.0.join("conflict.csv"), format!("{header}\n{row},0\n"))?;
    dir.fail(
        &["paper", "--session", "s", "--feed", "conflict.csv"],
        "Conflicting bar",
    )?;
    for flags in [
        ["--strategy", "DCA"],
        ["--manifest", "absent.json"],
        ["--timeframe", "1h"],
        ["--capital", "10000"],
    ] {
        let mut args = vec!["paper", "--session", "s", "--feed", "prices.csv"];
        args.extend(flags);
        dir.fail(&args, "Session already has a strategy")?;
    }
    assert_eq!(checkpoint, dir.read("s/session.json")?);

    fs::create_dir(dir.0.join("nonempty"))?;
    fs::write(dir.0.join("nonempty/keep"), b"keep")?;
    dir.fail(
        &["paper", "--session", "nonempty", "--feed", "prices.csv"],
        "Session directory is not empty",
    )?;
    assert_eq!(dir.read("nonempty/keep")?, b"keep");

    dir.fail(
        &[
            "paper",
            "--session",
            "other",
            "--feed",
            "prices.csv",
            "--checkpoint-every",
            "0",
        ],
        "--checkpoint-every must be positive",
    )?;
    Ok(())
}

#[test]
fn reuses_manifest_spec_across_csv_and_parquet_feeds() -> Result<()> {
    let dir = TestDir::new()?;
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../apps/platform/fixtures");
    fs::copy(fixture.join("hourly.csv"), dir.0.join("fixture.csv"))?;
    fs::copy(
        fixture.join("hourly.parquet"),
        dir.0.join("fixture.parquet"),
    )?;
    dir.success(&[
        "run",
        "--manifest-only",
        "--save-manifest",
        "spec.json",
        "--strategy",
        "DCA",
        "--capital",
        "4100",
        "--order-amount",
        "25",
        "--input",
        "prices.csv",
    ])?;
    dir.success(&[
        "run",
        "--strategy",
        "DCA",
        "--capital",
        "4100",
        "--order-amount",
        "25",
        "--input",
        "fixture.csv",
        "--ledger",
        "fixture-batch.csv",
    ])?;
    let csv = dir.paper("csv", "fixture.csv", &["--manifest", "spec.json"])?;
    let parquet = dir.paper("pq", "fixture.parquet", &["--manifest", "spec.json"])?;
    assert_eq!(csv, parquet);
    for session in ["csv", "pq"] {
        assert_eq!(
            dir.read(&format!("{session}/orders.csv"))?,
            dir.read("fixture-batch.csv")?
        );
    }

    let zero = dir.paper("init", "fixture.csv", &["--max-bars", "0"])?;
    assert_eq!(zero["applied"], 0);
    assert!(zero["last_timestamp"].is_null());
    // Simulate interruption between the initial checkpoint and log creation.
    fs::remove_file(dir.0.join("init/orders.csv"))?;
    fs::write(dir.0.join("init/bars.csv"), b"timestamp,o")?;
    let resumed = dir.paper("init", "fixture.csv", &[])?;
    assert!(resumed["applied"].as_u64().unwrap() > 0);
    Ok(())
}
