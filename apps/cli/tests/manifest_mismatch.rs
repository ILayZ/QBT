use anyhow::Result;
use serde_json::Value;
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDir(PathBuf);

impl TestDir {
    fn new() -> Result<Self> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!(
            "qbt-manifest-mismatch-{}-{now}",
            std::process::id()
        ));
        fs::create_dir(&path)?;
        let dir = Self(path);
        fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data/sample_btc_1h.csv"),
            dir.0.join("prices.csv"),
        )?;
        Ok(dir)
    }

    fn run(&self, args: &[&str]) -> Result<Output> {
        Ok(Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(args)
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

    fn save_manifest(&self) -> Result<()> {
        self.successful(&[
            "run",
            "--input",
            "prices.csv",
            "--strategy",
            "DCA",
            "--capital",
            "1800",
            "--order-amount",
            "10",
            "--daily-limit",
            "10",
            "--quote-currency",
            "EUR",
            "--output",
            "first.html",
            "--save-manifest",
            "run.json",
        ])
    }

    fn tamper(&self, edit: impl FnOnce(&mut Value)) -> Result<()> {
        let path = self.0.join("run.json");
        let mut manifest: Value = serde_json::from_str(&fs::read_to_string(&path)?)?;
        edit(&mut manifest);
        fs::write(path, serde_json::to_string_pretty(&manifest)?)?;
        Ok(())
    }

    fn replay_stderr(&self) -> Result<String> {
        let output = self.run(&[
            "replay",
            "--input",
            "prices.csv",
            "--manifest",
            "run.json",
            "--output",
            "replay.html",
        ])?;
        assert!(!output.status.success(), "tampered replay must fail");
        assert!(!self.0.join("replay.html").exists());
        Ok(String::from_utf8_lossy(&output.stderr).into_owned())
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn unsupported_manifest_version_reports_found_and_supported_versions() -> Result<()> {
    let dir = TestDir::new()?;
    dir.save_manifest()?;
    dir.tamper(|manifest| manifest["version"] = Value::from(2))?;
    let stderr = dir.replay_stderr()?;
    assert!(
        stderr.contains("Unsupported manifest version 2 (this QBT reads version 1)"),
        "{stderr}"
    );
    Ok(())
}

#[test]
fn dataset_mismatch_reports_manifest_and_computed_fingerprints() -> Result<()> {
    let dir = TestDir::new()?;
    dir.save_manifest()?;
    let fake = "0".repeat(32);
    dir.tamper(|manifest| manifest["bars_xxh3_128"] = Value::from(fake.clone()))?;
    let stderr = dir.replay_stderr()?;
    assert!(
        stderr.contains(&format!(
            "Dataset mismatch: manifest expects {fake}, input hashes to "
        )),
        "{stderr}"
    );
    Ok(())
}

#[test]
fn build_mismatch_reports_manifest_and_running_build_fingerprints() -> Result<()> {
    let dir = TestDir::new()?;
    dir.save_manifest()?;
    let fake = "ab".repeat(16);
    dir.tamper(|manifest| manifest["executable_xxh3_128"] = Value::from(fake.clone()))?;
    let stderr = dir.replay_stderr()?;
    assert!(
        stderr.contains(&format!(
            "QBT build mismatch: manifest was saved by build {fake}, this binary is "
        )),
        "{stderr}"
    );
    Ok(())
}
