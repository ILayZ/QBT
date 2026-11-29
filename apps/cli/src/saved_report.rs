use anyhow::{Context, Result, ensure};
use qbt_engine::backtest::BacktestResult;
use qbt_engine::report::{HtmlReport, ReportData};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::Path;

const KIND: &str = "qbt-report";
const VERSION: u32 = 1;
const EXPORT_HELP: &str = "Required input is a QBT report-data JSON file. Export it with `qbt run --input DATASET --report-data results.qbt.json`, then run `qbt report --input results.qbt.json --output report.html`. Summary, equity, and manifest files are separate exports.";

#[derive(Serialize, Deserialize)]
struct SavedReport<'a, T> {
    kind: &'a str,
    version: u32,
    data: T,
}

pub(crate) fn save(path: &Path, report: &ReportData) -> Result<()> {
    let mut writer = BufWriter::new(File::create(path)?);
    serde_json::to_writer(
        &mut writer,
        &SavedReport {
            kind: KIND,
            version: VERSION,
            data: report,
        },
    )?;
    writer.flush()?;
    Ok(())
}

pub(crate) fn render(input: &Path, output: &Path) -> Result<()> {
    let json = fs::read_to_string(input).with_context(|| {
        format!(
            "Reading report data from {}. {EXPORT_HELP}",
            input.display()
        )
    })?;

    // Keep accepting arrays that older callers serialized from engine results.
    if json.trim_start().starts_with('[') {
        let results: Vec<BacktestResult> = serde_json::from_str(&json)
            .with_context(|| format!("Invalid legacy result array. {EXPORT_HELP}"))?;
        return HtmlReport::generate(&results, output);
    }

    let saved: SavedReport<'_, &RawValue> = serde_json::from_str(&json)
        .with_context(|| format!("Incompatible report artifact. {EXPORT_HELP}"))?;
    ensure!(
        saved.kind == KIND,
        "Unsupported report artifact kind {:?}. {EXPORT_HELP}",
        saved.kind
    );
    ensure!(
        saved.version == VERSION,
        "Unsupported QBT report-data version {} (supported: {VERSION}). {EXPORT_HELP}",
        saved.version
    );
    let report: ReportData = serde_json::from_str(saved.data.get())
        .with_context(|| format!("Invalid QBT report data. {EXPORT_HELP}"))?;
    report
        .write_html(output)
        .with_context(|| format!("Rendering saved QBT report data from {}", input.display()))
}
