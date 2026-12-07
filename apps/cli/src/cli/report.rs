use crate::manifest::distinct_paths;
use crate::progress::ProgressFile;
use crate::saved_report;
use anyhow::Result;
use argh::FromArgs;
use qbt_engine::data::PriceSeries;
use qbt_engine::run::RunSpec;
use qbt_report::json::DatasetMetadata;
use std::path::{Path, PathBuf};

/// Generate HTML from report data saved by run or replay
#[derive(FromArgs)]
#[argh(subcommand, name = "report")]
pub struct ReportArgs {
    /// input JSON file created by run or replay with --report-data
    #[argh(option)]
    pub input: PathBuf,
    /// output HTML path
    #[argh(option, default = r#"std::path::PathBuf::from("report.html")"#)]
    pub output: PathBuf,
}

impl ReportArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.output)])?;
        saved_report::render(&self.input, &self.output)?;
        println!("Report written to {}", self.output.display());
        Ok(())
    }
}

pub(super) fn series_symbol(metadata: &DatasetMetadata) -> String {
    metadata.symbol.clone().unwrap_or_else(|| "DATA".to_owned())
}

pub(super) struct ReportPaths<'a> {
    pub(super) html: &'a Path,
    pub(super) ledger: Option<&'a Path>,
    pub(super) summary: Option<&'a Path>,
    pub(super) equity: Option<&'a Path>,
    pub(super) report_data: Option<&'a Path>,
}

pub(super) const ORDER_HEADER: &str =
    "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash";

pub(super) fn write_order_event(
    mut writer: impl std::io::Write,
    name: &str,
    e: &qbt_engine::backtest::OrderEvent,
) -> std::io::Result<()> {
    writeln!(
        writer,
        "{},{},{},{},{},{},{},{},{}",
        name,
        e.signal_time.to_rfc3339(),
        e.execution_time.to_rfc3339(),
        e.side,
        e.status,
        e.price,
        e.quantity,
        e.fee,
        e.cash
    )
}

pub(super) fn render(
    spec: &RunSpec,
    series: &PriceSeries,
    metadata: &DatasetMetadata,
    paths: &ReportPaths<'_>,
) -> Result<()> {
    use qbt_report::ReportData;
    use std::io::{BufWriter, Write};

    let mut progress = ProgressFile::from_environment();
    let mut ledger = paths
        .ledger
        .map(std::fs::File::create)
        .transpose()?
        .map(BufWriter::new);
    if let Some(w) = &mut ledger {
        writeln!(w, "{ORDER_HEADER}")?;
    }
    let results = spec.execute_with_progress(
        series,
        |name, e| {
            if let Some(w) = &mut ledger {
                write_order_event(w, name, &e)?;
            }
            Ok(())
        },
        |event| progress.simulation(event),
    )?;
    for result in &results {
        for warning in qbt_report::strategy_warnings(result) {
            eprintln!("warning: {}: {warning}", result.strategy_name);
        }
    }
    progress.rendering();
    if let Some(w) = &mut ledger {
        w.flush()?;
    }
    if let Some(path) = paths.summary {
        qbt_report::json::summary_with_metadata(path, &results, metadata)?;
    }
    if let Some(path) = paths.equity {
        qbt_report::json::equity(path, series, &results)?;
    }
    let report = ReportData::with_currency(
        &results,
        spec.include_benchmarks,
        metadata.quote_currency.as_deref(),
    )?;
    report.write_html(paths.html)?;
    if let Some(path) = paths.report_data {
        saved_report::save(path, &report)?;
    }

    println!("Report written to {}", paths.html.display());
    Ok(())
}
