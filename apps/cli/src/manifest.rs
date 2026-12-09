use anyhow::{Context, Result, ensure};
use qbt_engine::data::PriceSeries;
use qbt_engine::portfolio::PortfolioSpec;
use qbt_engine::run::RunSpec;
use qbt_report::json::DatasetMetadata;
use serde::{Deserialize, Serialize};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use xxhash_rust::xxh3::Xxh3;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RunManifest {
    version: u32,
    executable_xxh3_128: String,
    bars_xxh3_128: String,
    pub spec: RunSpec,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub windows: Option<qbt_engine::backtest::WalkForwardConfig>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub optimize: Option<qbt_engine::search::SearchSpec>,
    #[serde(default, skip_serializing_if = "DatasetMetadata::is_empty")]
    pub dataset_metadata: DatasetMetadata,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PortfolioManifest {
    version: u32,
    kind: PortfolioKind,
    executable_xxh3_128: String,
    legs: Vec<PortfolioManifestLeg>,
    pub spec: PortfolioSpec,
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum PortfolioKind {
    Portfolio,
}

#[derive(Deserialize)]
struct ManifestDiscriminator {
    kind: Option<String>,
    bars_xxh3_128: Option<serde::de::IgnoredAny>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct PortfolioManifestLeg {
    symbol: String,
    bars_xxh3_128: String,
    quote_currency: Option<String>,
}

pub(crate) fn executable_hash() -> Result<String> {
    let mut file = File::open(std::env::current_exe()?)?;
    let mut hash = Xxh3::new();
    let mut buf = [0; 65536];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hash.update(&buf[..n]);
    }
    Ok(format!("{:032x}", hash.digest128()))
}

pub(crate) fn bars_hash(series: &PriceSeries) -> String {
    let mut hash = Xxh3::new();
    for bar in &series.bars {
        hash.update(&bar.timestamp.timestamp().to_le_bytes());
        hash.update(&bar.timestamp.timestamp_subsec_nanos().to_le_bytes());
        for value in [bar.open, bar.high, bar.low, bar.close, bar.volume] {
            hash.update(&value.to_le_bytes());
        }
    }
    format!("{:032x}", hash.digest128())
}

impl RunManifest {
    pub fn new(
        series: &PriceSeries,
        spec: RunSpec,
        dataset_metadata: DatasetMetadata,
    ) -> Result<Self> {
        Ok(Self {
            version: 1,
            executable_xxh3_128: executable_hash()?,
            bars_xxh3_128: bars_hash(series),
            spec,
            windows: None,
            optimize: None,
            dataset_metadata,
        })
    }

    pub fn load(path: &Path) -> Result<Self> {
        let manifest = fs::read(path)?;
        let discriminator: ManifestDiscriminator = serde_json::from_slice(&manifest)?;
        ensure!(
            discriminator.kind.as_deref() != Some("portfolio"),
            "Use qbt portfolio --manifest"
        );
        Ok(serde_json::from_slice(&manifest)?)
    }

    pub fn verify(&self, series: &PriceSeries) -> Result<()> {
        ensure!(
            self.version == 1,
            "Unsupported manifest version {} (this QBT reads version 1)",
            self.version
        );
        ensure!(
            self.spec.version == RunSpec::VERSION,
            "Unsupported run spec version {} (this QBT reads version {})",
            self.spec.version,
            RunSpec::VERSION
        );
        let bars = bars_hash(series);
        ensure!(
            self.bars_xxh3_128 == bars,
            "Dataset mismatch: manifest expects {}, input hashes to {bars}",
            self.bars_xxh3_128
        );
        let executable = executable_hash()?;
        ensure!(
            self.executable_xxh3_128 == executable,
            "QBT build mismatch: manifest was saved by build {}, this binary is {executable}",
            self.executable_xxh3_128
        );
        Ok(())
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        save_manifest(path, self)
    }
}

impl PortfolioManifest {
    pub fn new(spec: PortfolioSpec, series: &[PriceSeries]) -> Result<Self> {
        ensure!(
            spec.legs.len() == series.len(),
            "Portfolio manifest leg count mismatch"
        );
        let legs = spec
            .legs
            .iter()
            .zip(series)
            .map(|(leg, data)| PortfolioManifestLeg {
                symbol: leg.symbol.clone(),
                bars_xxh3_128: bars_hash(data),
                quote_currency: leg.quote_currency.clone(),
            })
            .collect();
        Ok(Self {
            version: 1,
            kind: PortfolioKind::Portfolio,
            executable_xxh3_128: executable_hash()?,
            legs,
            spec,
        })
    }

    pub fn load(path: &Path) -> Result<Self> {
        let manifest = fs::read(path)?;
        let discriminator: ManifestDiscriminator = serde_json::from_slice(&manifest)?;
        ensure!(
            discriminator.kind.is_some() || discriminator.bars_xxh3_128.is_none(),
            "Use qbt replay --manifest"
        );
        Ok(serde_json::from_slice(&manifest)?)
    }

    pub fn verify(&self, series: &[PriceSeries]) -> Result<()> {
        ensure!(
            self.version == 1,
            "Unsupported manifest version {} (this QBT reads version 1)",
            self.version
        );
        self.spec.validate_version()?;
        ensure!(
            self.legs.len() == self.spec.legs.len() && self.legs.len() == series.len(),
            "Portfolio manifest leg count mismatch"
        );
        for ((saved, spec), data) in self.legs.iter().zip(&self.spec.legs).zip(series) {
            ensure!(
                saved.symbol == spec.symbol && saved.symbol == data.symbol,
                "Leg {}: portfolio manifest symbol does not match the spec",
                spec.symbol
            );
            ensure!(
                saved.quote_currency == spec.quote_currency,
                "Leg {}: portfolio manifest quote currency does not match the spec",
                spec.symbol
            );
            let bars = bars_hash(data);
            ensure!(
                saved.bars_xxh3_128 == bars,
                "Leg {}: Dataset mismatch: manifest expects {}, input hashes to {bars}",
                spec.symbol,
                saved.bars_xxh3_128
            );
        }
        let executable = executable_hash()?;
        ensure!(
            self.executable_xxh3_128 == executable,
            "QBT build mismatch: manifest was saved by build {}, this binary is {executable}",
            self.executable_xxh3_128
        );
        Ok(())
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        save_manifest(path, self)
    }
}

fn save_manifest(path: &Path, manifest: &impl Serialize) -> Result<()> {
    let json = serde_json::to_vec_pretty(manifest)?;
    let mut file = File::create_new(path).context("Choose a new manifest path")?;
    file.write_all(&json)?;
    Ok(())
}

fn resolved(path: &Path) -> Result<PathBuf> {
    if path.try_exists()? {
        return Ok(path.canonicalize()?);
    }
    ensure!(
        fs::symlink_metadata(path).is_err(),
        "Dangling output symlink: {}",
        path.display()
    );
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    Ok(parent
        .canonicalize()?
        .join(path.file_name().context("Expected a file path")?))
}

pub fn distinct_paths(paths: &[Option<&Path>]) -> Result<()> {
    let mut seen: Vec<PathBuf> = Vec::new();
    for path in paths.iter().flatten() {
        let path = resolved(path)?;
        for prior in &seen {
            ensure!(prior != &path, "Choose separate input and output paths");
            if prior.exists() && path.exists() {
                ensure!(
                    !same_file::is_same_file(prior, &path)?,
                    "Paths refer to the same file"
                );
            }
        }
        seen.push(path);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_portfolio_manifest_loads_without_relaxing_executable_check() -> Result<()> {
        // Historical schema fixture with placeholder fingerprints: parsing is
        // supported independently of replay's executable and dataset identity checks.
        let path =
            Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/portfolio-manifest-v1.json");
        let mut manifest = PortfolioManifest::load(&path)?;
        assert_eq!(manifest.version, 1);
        assert_eq!(manifest.spec.version, 1);
        manifest.spec.validate_version()?;
        manifest.spec.version = 3;
        let error = manifest.spec.validate_version().unwrap_err().to_string();
        assert!(error.contains("version 3"));
        assert!(error.contains("reads versions 1 and 2"));
        Ok(())
    }
}
