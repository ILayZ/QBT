use super::report::{ReportPaths, render, series_symbol};
use super::walk_forward::render_windows;
use crate::manifest::{RunManifest, distinct_paths};
use anyhow::Result;
use argh::FromArgs;
use qbt_engine::data::PriceSeries;
use std::path::PathBuf;

/// Replay a saved run against its original dataset
#[derive(FromArgs)]
#[argh(subcommand, name = "replay")]
pub struct ReplayArgs {
    /// saved JSON run manifest
    #[argh(option)]
    pub manifest: PathBuf,
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// output report path
    #[argh(option, default = r#"PathBuf::from("report.html")"#)]
    pub output: PathBuf,
    /// optional order ledger CSV
    #[argh(option)]
    pub ledger: Option<PathBuf>,
    /// portfolio summary JSON path
    #[argh(option)]
    pub summary: Option<PathBuf>,
    /// per-bar equity JSON path
    #[argh(option)]
    pub equity: Option<PathBuf>,
    /// write a versioned JSON input for qbt report
    #[argh(option)]
    pub report_data: Option<PathBuf>,
}

impl ReplayArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[
            Some(&self.input),
            Some(&self.output),
            self.ledger.as_deref(),
            Some(&self.manifest),
            self.summary.as_deref(),
            self.equity.as_deref(),
            self.report_data.as_deref(),
        ])?;
        let manifest = RunManifest::load(&self.manifest)?;
        let series = PriceSeries::from_path_with(
            &self.input,
            series_symbol(&manifest.dataset_metadata),
            manifest.spec.config.timeframe,
        )?;
        manifest.verify(&series)?;
        manifest.spec.validate()?;
        anyhow::ensure!(
            manifest.optimize.is_none() || manifest.windows.is_some(),
            "Optimized manifests require walk-forward windows"
        );
        if let Some(windows) = &manifest.windows {
            anyhow::ensure!(
                self.ledger.is_none() && self.equity.is_none() && self.report_data.is_none(),
                "Windowed runs support HTML and summary outputs"
            );
            return render_windows(
                &manifest.spec,
                &series,
                windows,
                manifest.optimize.as_ref(),
                manifest.dataset_metadata.quote_currency.as_deref(),
                &self.output,
                self.summary.as_deref(),
            );
        }
        render(
            &manifest.spec,
            &series,
            &manifest.dataset_metadata,
            &ReportPaths {
                html: &self.output,
                ledger: self.ledger.as_deref(),
                summary: self.summary.as_deref(),
                equity: self.equity.as_deref(),
                report_data: self.report_data.as_deref(),
            },
        )
    }
}
