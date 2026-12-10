use anyhow::{Result, ensure};
use qbt_engine::data::PriceSeries;
use std::path::{Path, PathBuf};

#[allow(dead_code)]
#[path = "../src/manifest.rs"]
mod manifest;

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

#[test]
fn legacy_dataset_hashes() -> Result<()> {
    // Measured with the Polars implementation before the Arrow migration.
    for (name, hash) in [
        (
            "data/bar-rule-hourly.csv",
            "dd7aae7c2efb55d18574ad51fc2f732d",
        ),
        ("data/sample_btc_1h.csv", "263f7a71e65fc6e90680ade10514ef85"),
        (
            "data/thin-volume-hourly.csv",
            "2ed9d25ba95052d8333ee96d9d14aac9",
        ),
        (
            "apps/platform/fixtures/hourly.csv",
            "b3978b794aacc43a518e6ea1e0431eb6",
        ),
        (
            "apps/platform/fixtures/hourly.parquet",
            "b3978b794aacc43a518e6ea1e0431eb6",
        ),
        (
            "apps/platform/fixtures/invalid_ohlc.csv",
            "1d74cad8b63364e4ef5c7a92d90290a9",
        ),
        (
            "apps/platform/fixtures/invalid_ohlc.parquet",
            "1d74cad8b63364e4ef5c7a92d90290a9",
        ),
        (
            "apps/cli/tests/fixtures/legacy-polars.parquet",
            "b3978b794aacc43a518e6ea1e0431eb6",
        ),
    ] {
        let series = PriceSeries::from_path_unvalidated(&repo().join(name), "BTC".into())?;
        assert_eq!(manifest::bars_hash(&series), hash, "{name}");
        assert_eq!(
            series.validate().is_err(),
            name.contains("invalid_ohlc"),
            "{name}"
        );
    }
    Ok(())
}

#[test]
fn signed_zero_matches_legacy_fixture_hashes() -> Result<()> {
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    for (file, bits, hash) in [
        (
            "csv-integer-negative-zero.csv",
            0.0_f64.to_bits(),
            "2b354e46025dd8b0b1f5e83a239acb9f",
        ),
        (
            "csv-decimal-negative-zero.csv",
            (-0.0_f64).to_bits(),
            "a5dc5da5894aa79cdf1bb4bd19d565d5",
        ),
    ] {
        let series = PriceSeries::from_path(&fixtures.join(file), "BTC".into())?;
        ensure!(
            series.bars.iter().any(|bar| bar.volume.to_bits() == bits),
            "unexpected zero sign in {file}"
        );
        assert_eq!(manifest::bars_hash(&series), hash, "{file}");
    }
    Ok(())
}

#[test]
fn parquet_output_preserves_bar_hashes_or_rejects_precision_loss() -> Result<()> {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos();
    let dir = std::env::temp_dir().join(format!("qbt-precision-{}-{nonce}", std::process::id()));
    // Exclusive creation keeps the fixture isolated from leftovers of earlier runs.
    std::fs::create_dir(&dir)?;
    // Armed only after this run created the directory, so it never deletes a
    // directory it does not own, and it also cleans up when an assertion panics.
    let _cleanup = RemoveDirOnDrop(dir.clone());
    (|| {
        let header = "timestamp,open,high,low,close,volume\n";
        let aligned = dir.join("aligned.csv");
        std::fs::write(
            &aligned,
            format!(
                "{header}2020-01-01T00:00:00Z,10,11,9,10,1\n2020-01-01T01:00:00.250Z,10,11,9,10,1\n"
            ),
        )?;
        let fractional = dir.join("fractional.csv");
        std::fs::write(
            &fractional,
            format!(
                "{header}2020-01-01T00:00:00Z,10,11,9,10,1\n2020-01-01T01:00:00.000000500Z,10,11,9,10,1\n"
            ),
        )?;
        for input in [
            aligned.clone(),
            repo().join("apps/cli/tests/fixtures/legacy-polars.parquet"),
        ] {
            let series = PriceSeries::from_path_unvalidated(&input, "BTC".into())?;
            let output = dir.join("aligned.parquet");
            series.to_parquet(&output)?;
            let loaded = PriceSeries::from_path_unvalidated(&output, "BTC".into())?;
            assert_eq!(
                manifest::bars_hash(&loaded),
                manifest::bars_hash(&series),
                "{}",
                input.display()
            );
            std::fs::remove_file(output)?;
        }

        let series = PriceSeries::from_path_unvalidated(&fractional, "BTC".into())?;
        let source = std::fs::read(&fractional)?;
        let output = dir.join("fractional.parquet");
        let error = series.to_parquet(&output).unwrap_err().to_string();
        ensure!(
            error.contains("2020-01-01T01:00:00.000000500Z")
                && error.contains("whole milliseconds")
                && error.contains("was not created or modified"),
            "unexpected error: {error}"
        );
        ensure!(!output.exists(), "rejected output was created");
        assert_eq!(std::fs::read(&fractional)?, source);
        Ok(())
    })()
}

/// Removes a test-owned temporary directory when dropped, including during a panic.
struct RemoveDirOnDrop(PathBuf);

impl Drop for RemoveDirOnDrop {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[test]
fn current_cli_reads_existing_and_rewritten_parquet() -> Result<()> {
    let source = repo().join("apps/cli/tests/fixtures/legacy-polars.parquet");
    let series = PriceSeries::from_path(&source, "BTC".into())?;
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos();
    let dir = std::env::temp_dir().join(format!("qbt-compat-{}-{nonce}", std::process::id()));
    std::fs::create_dir(&dir)?;
    let _cleanup = RemoveDirOnDrop(dir.clone());
    let rewritten = dir.join("arrow.parquet");
    series.to_parquet(&rewritten)?;

    let expected_hash = manifest::bars_hash(&series);
    for (input, manifest_path) in [
        (source, dir.join("legacy.json")),
        (rewritten, dir.join("rewritten.json")),
    ] {
        let output = std::process::Command::new(env!("CARGO_BIN_EXE_qbt"))
            .args(["run", "--strategy", "dca", "--manifest-only", "--input"])
            .arg(&input)
            .arg("--save-manifest")
            .arg(&manifest_path)
            .output()?;
        ensure!(
            output.status.success(),
            "current CLI rejected {}: {}",
            input.display(),
            String::from_utf8_lossy(&output.stderr)
        );
        let value: serde_json::Value = serde_json::from_slice(&std::fs::read(manifest_path)?)?;
        assert_eq!(value["bars_xxh3_128"], expected_hash, "{}", input.display());
    }
    Ok(())
}
