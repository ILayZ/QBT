use crate::manifest::{bars_hash, distinct_paths, executable_hash};
use anyhow::{Context, Result, ensure};
use argh::FromArgs;
use qbt_engine::{
    data::PriceSeries,
    search::{MAX_WORKERS, SearchDataset},
    stress::{StressOutput, StressSpec, run_stress},
};
use std::{
    fs::File,
    io::Write,
    path::{Path, PathBuf},
};

/// Simulate cost shocks and seeded historical resamples
#[derive(FromArgs)]
#[argh(subcommand, name = "stress")]
pub struct StressArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    input: PathBuf,
    /// stress specification JSON path
    #[argh(option)]
    spec: PathBuf,
    /// new output JSON path
    #[argh(option)]
    output: PathBuf,
    /// optional new HTML report path
    #[argh(option)]
    report: Option<PathBuf>,
    /// number of parallel bootstrap workers
    #[argh(option, default = "1")]
    workers: usize,
}

impl StressArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[
            Some(&self.input),
            Some(&self.spec),
            Some(&self.output),
            self.report.as_deref(),
        ])?;
        ensure!(
            (1..=MAX_WORKERS).contains(&self.workers),
            "workers must be between 1 and {MAX_WORKERS}"
        );
        for path in std::iter::once(self.output.as_path()).chain(self.report.as_deref()) {
            ensure!(
                !path.try_exists()?,
                "Choose a new stress output path: {}",
                path.display()
            );
        }
        let spec: StressSpec = serde_json::from_reader(File::open(&self.spec)?)
            .context("Read stress specification")?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".to_owned(), spec.config.timeframe)?;
        let executable_xxh3_128 = executable_hash()?;
        let outcome = run_stress(&spec, &series, self.workers)?;
        let output = StressOutput {
            version: 1,
            spec,
            executable_xxh3_128,
            outcome,
            quantile_convention: "nearest-rank",
            dataset: SearchDataset {
                bars_xxh3_128: bars_hash(&series),
                rows: series.len(),
                start: series.bars[0].timestamp,
                end: series.bars[series.len() - 1].timestamp,
                quote_currency: None,
            },
        };
        let json = serde_json::to_vec_pretty(&output)?;
        let report = self
            .report
            .as_ref()
            .map(|_| qbt_report::stress::render_html(&output));
        create(&self.output, &json)?;
        if let Some((path, html)) = self.report.as_ref().zip(report) {
            create(path, html.as_bytes())?;
        }
        Ok(())
    }
}

fn create(path: &Path, content: &[u8]) -> Result<()> {
    File::options()
        .write(true)
        .create_new(true)
        .open(path)
        .with_context(|| format!("Choose a new stress output path: {}", path.display()))?
        .write_all(content)?;
    Ok(())
}
