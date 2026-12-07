use crate::manifest::{bars_hash, distinct_paths, executable_hash};
use crate::progress::ProgressFile;
use anyhow::{Context, Result};
use argh::FromArgs;
use qbt_engine::backtest::Backtester;
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::search::{MAX_WORKERS, SearchDataset, SearchOutput, SearchSpec, run_trials};
use qbt_engine::strategy::catalog::parse_parameter_value_for;
use std::path::PathBuf;

/// Search parameter combinations on one price series
#[derive(FromArgs)]
#[argh(subcommand, name = "search")]
pub struct SearchArgs {
    /// input CSV or Parquet file
    #[argh(option)]
    pub input: PathBuf,
    /// JSON search specification
    #[argh(option)]
    pub spec: PathBuf,
    /// output JSON result path (must not already exist)
    #[argh(option)]
    pub output: Option<PathBuf>,
    /// print validated resolved JSON without creating output
    #[argh(switch)]
    pub validate_only: bool,
    /// bound the search space while validating for a hosted run
    #[argh(option)]
    pub max_candidates: Option<usize>,
    /// number of parallel workers
    #[argh(option, default = "default_workers()")]
    pub workers: usize,
}

/// Render a heatmap of saved parameter search results
#[derive(FromArgs)]
#[argh(subcommand, name = "search-report")]
pub struct SearchReportArgs {
    /// input JSON result from qbt search
    #[argh(option)]
    pub input: PathBuf,
    /// output HTML path
    #[argh(option)]
    pub output: PathBuf,
    /// parameter on the horizontal axis (defaults to the first dimension)
    #[argh(option)]
    pub x: Option<String>,
    /// parameter on the vertical axis (defaults to the second dimension)
    #[argh(option)]
    pub y: Option<String>,
    /// fix a non-axis dimension to a domain value using id=value (repeatable)
    #[argh(option)]
    pub fix: Vec<String>,
}

fn default_workers() -> usize {
    std::thread::available_parallelism()
        .map(|workers| workers.get())
        .unwrap_or(1)
}

impl SearchArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.spec), self.output.as_deref()])?;
        anyhow::ensure!(
            (1..=MAX_WORKERS).contains(&self.workers),
            "workers must be between 1 and {MAX_WORKERS}"
        );
        let spec: SearchSpec = serde_json::from_reader(std::fs::File::open(&self.spec)?)?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".to_owned(), spec.config.timeframe)?;
        if self.validate_only {
            anyhow::ensure!(
                self.output.is_none(),
                "--validate-only does not write --output"
            );
            anyhow::ensure!(!series.bars.is_empty(), "Price series has no bars");
            spec.shape(self.max_candidates)?;
            if self.max_candidates.is_some() {
                anyhow::ensure!(
                    !spec.space.is_empty(),
                    "Parameter search requires at least one search dimension"
                );
                let slices = spec
                    .domain_values()?
                    .iter()
                    .skip(2)
                    .map(Vec::len)
                    .product::<usize>();
                anyhow::ensure!(
                    slices <= qbt_report::search::MAX_SLICES,
                    "Too many default heatmap slices ({slices}); narrow the search space"
                );
            }
            println!("{}", serde_json::to_string(&spec)?);
            return Ok(());
        }
        let output_path = self.output.as_ref().context("Search requires --output")?;
        anyhow::ensure!(
            self.max_candidates.is_none(),
            "--max-candidates requires --validate-only"
        );
        anyhow::ensure!(
            !output_path.try_exists()?,
            "Choose a new search output path"
        );
        use qbt_engine::run::{ProgressUnit, RunProgress};
        use std::sync::{
            Mutex,
            atomic::{AtomicUsize, Ordering},
        };
        let mut progress = ProgressFile::from_environment();
        let stats = if progress.enabled() {
            let (_, total) = spec.shape(None)?;
            progress.trial(RunProgress {
                unit: ProgressUnit::Trials,
                completed: 0,
                total,
            });
            Some((Mutex::new(progress), AtomicUsize::new(0), total))
        } else {
            None
        };
        let backtester = Backtester::new(spec.config.clone());
        let outcome = run_trials(&spec, self.workers, |strategy| {
            let result = backtester.run_with_budget(&series, strategy, &spec.budget, |_| Ok(()));
            if let Some((file, done, total)) = &stats {
                let mut file = file.lock().expect("search progress writer");
                let completed = done.fetch_add(1, Ordering::Relaxed) + 1;
                file.trial(RunProgress {
                    unit: ProgressUnit::Trials,
                    completed,
                    total: *total,
                });
            }
            result
        })?;
        let output = SearchOutput {
            version: 1,
            spec,
            dataset: SearchDataset {
                bars_xxh3_128: bars_hash(&series),
                rows: series.len(),
                start: series
                    .bars
                    .first()
                    .context("Price series has no bars")?
                    .timestamp,
                end: series
                    .bars
                    .last()
                    .context("Price series has no bars")?
                    .timestamp,
                quote_currency: None,
            },
            executable_xxh3_128: executable_hash()?,
            outcome,
        };
        let json = serde_json::to_vec_pretty(&serde_json::to_value(output)?)?;
        let mut file = std::fs::File::options()
            .write(true)
            .create_new(true)
            .open(output_path)
            .context("Choose a new search output path")?;
        use std::io::Write;
        file.write_all(&json)?;
        Ok(())
    }
}

impl SearchReportArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[Some(&self.input), Some(&self.output)])?;
        let output: SearchOutput = serde_json::from_reader(std::fs::File::open(&self.input)?)?;
        let x = self
            .x
            .as_deref()
            .or_else(|| output.spec.space.first().map(|domain| domain.id.as_str()))
            .context("Search report requires at least one search dimension")?;
        let y = self
            .y
            .as_deref()
            .or_else(|| output.spec.space.get(1).map(|domain| domain.id.as_str()));
        let fixed = self
            .fix
            .iter()
            .map(|raw| {
                let (id, value) = raw
                    .split_once('=')
                    .with_context(|| format!("--fix expects id=value, got '{raw}'"))?;
                let value = parse_parameter_value_for(id, value, Timeframe::default())?;
                Ok((id.to_owned(), value))
            })
            .collect::<Result<Vec<_>>>()?;
        let html = qbt_report::search::render_html(&output, x, y, &fixed)?;
        std::fs::write(&self.output, html)?;
        println!("Report written to {}", self.output.display());
        Ok(())
    }
}
