use anyhow::{Context, Result, ensure};
use argh::FromArgs;
use qbt_engine::{
    backtest::OrderEvent,
    data::PriceSeries,
    portfolio::{MissingBars, PortfolioSpec, run_portfolio},
};
use qbt_report::ReportData;
use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    io::{BufWriter, ErrorKind, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicUsize, Ordering},
};

use crate::manifest::{PortfolioManifest, distinct_paths};

/// Backtest multiple symbols with one shared cash account
#[derive(FromArgs)]
#[argh(subcommand, name = "portfolio")]
pub struct PortfolioArgs {
    /// portfolio specification JSON path; its budget.daily_limit caps each leg's buys per
    /// UTC date separately (per-leg scope, not account-wide) while all legs share one cash
    /// account
    #[argh(option)]
    spec: Option<PathBuf>,
    /// replay an existing portfolio manifest
    #[argh(option)]
    manifest: Option<PathBuf>,
    /// symbol and price file as SYMBOL=PATH (repeatable)
    #[argh(option)]
    input: Vec<String>,
    /// output HTML report path
    #[argh(option, default = "PathBuf::from(\"report.html\")")]
    output: PathBuf,
    /// optional order ledger CSV path
    #[argh(option)]
    ledger: Option<PathBuf>,
    /// optional summary JSON path
    #[argh(option)]
    summary: Option<PathBuf>,
    /// optional equity JSON path
    #[argh(option)]
    equity: Option<PathBuf>,
    /// save the reproducible portfolio manifest
    #[argh(option)]
    save_manifest: Option<PathBuf>,
}

impl PortfolioArgs {
    pub fn execute(&self) -> Result<()> {
        ensure!(
            self.spec.is_some() != self.manifest.is_some(),
            "Specify exactly one of --spec or --manifest"
        );
        let mut inputs = BTreeMap::new();
        for input in &self.input {
            let (symbol, path) = input
                .split_once('=')
                .filter(|(symbol, path)| !symbol.is_empty() && !path.is_empty())
                .with_context(|| format!("Expected --input SYMBOL=PATH, got {input:?}"))?;
            ensure!(
                inputs.insert(symbol, Path::new(path)).is_none(),
                "Duplicate input symbol {symbol}"
            );
        }
        let paths = [
            self.spec.as_deref(),
            self.manifest.as_deref(),
            Some(&self.output),
            self.ledger.as_deref(),
            self.summary.as_deref(),
            self.equity.as_deref(),
            self.save_manifest.as_deref(),
        ]
        .into_iter()
        .chain(inputs.values().copied().map(Some))
        .collect::<Vec<_>>();
        let manifest = self
            .manifest
            .as_deref()
            .map(PortfolioManifest::load)
            .transpose()?;
        let spec_file: Option<PortfolioSpec> = self
            .spec
            .as_deref()
            .map(|path| Ok::<_, anyhow::Error>(serde_json::from_slice(&fs::read(path)?)?))
            .transpose()?;
        let spec = spec_file
            .as_ref()
            .or_else(|| manifest.as_ref().map(|m| &m.spec))
            .unwrap();
        ensure!(
            (1..=PortfolioSpec::MAX_LEGS).contains(&spec.legs.len()),
            "Portfolio needs 1 to {} legs",
            PortfolioSpec::MAX_LEGS
        );
        let mut expected = BTreeSet::new();
        for leg in &spec.legs {
            ensure!(
                expected.insert(leg.symbol.as_str()),
                "Duplicate leg symbol {}",
                leg.symbol
            );
        }
        let provided = inputs.keys().copied().collect::<BTreeSet<_>>();
        let missing = expected.difference(&provided).copied().collect::<Vec<_>>();
        let extra = provided.difference(&expected).copied().collect::<Vec<_>>();
        ensure!(
            missing.is_empty() && extra.is_empty(),
            "Portfolio input symbols do not match the spec (missing: {}; extra: {})",
            missing.join(", "),
            extra.join(", ")
        );
        distinct_paths(&paths)?;
        if let Some(path) = &self.save_manifest {
            ensure!(!path.try_exists()?, "Choose a new manifest path");
        }
        let series = spec
            .legs
            .iter()
            .map(|leg| {
                let path = inputs[leg.symbol.as_str()];
                let symbol = leg.symbol.clone();
                match spec.missing_bars {
                    MissingBars::Error => {
                        PriceSeries::from_path_with(path, symbol, spec.config.timeframe)
                    }
                    MissingBars::Skip => PriceSeries::from_path_unvalidated(path, symbol),
                }
                .with_context(|| format!("Leg {}: {}", leg.symbol, path.display()))
            })
            .collect::<Result<Vec<_>>>()?;
        if let Some(manifest) = &manifest {
            spec.validate(&series)?;
            manifest.verify(&series)?;
        }
        // Keep the ledger streaming, but do not expose any file while simulation
        // or artifact rendering can still fail.
        let report_output = StagedArtifact::new(&self.output)?;
        let ledger_output = self
            .ledger
            .as_deref()
            .map(StagedArtifact::new)
            .transpose()?;
        let summary_output = self
            .summary
            .as_deref()
            .map(StagedArtifact::new)
            .transpose()?;
        let equity_output = self
            .equity
            .as_deref()
            .map(StagedArtifact::new)
            .transpose()?;
        let manifest_output = self
            .save_manifest
            .as_deref()
            .map(StagedArtifact::new)
            .transpose()?;
        let mut ledger = ledger_output
            .as_ref()
            .map(|output| open_ledger(&output.file))
            .transpose()?;
        let result = run_portfolio(spec, &series, |symbol, strategy, event| {
            if let Some(writer) = &mut ledger {
                write_event(writer, symbol, strategy, event)?;
            }
            Ok(())
        })?;
        if let Some(mut writer) = ledger {
            writer.flush()?;
        }
        let quote_currency = spec
            .legs
            .iter()
            .find_map(|leg| leg.quote_currency.as_deref());
        if let Some(output) = &summary_output {
            qbt_report::json::portfolio_summary(&output.file, &result, quote_currency)?;
        }
        if let Some(output) = &equity_output {
            qbt_report::json::portfolio_equity(&output.file, &result)?;
        }
        let legs = result
            .legs
            .iter()
            .zip(spec.legs.iter().map(|leg| leg.strategy.name()));
        ReportData::portfolio(&result.result, legs, quote_currency)?
            .write_html(&report_output.file)?;
        if let Some(output) = &manifest_output {
            match manifest {
                Some(manifest) => manifest.save(&output.file)?,
                None => PortfolioManifest::new(spec_file.unwrap(), &series)?.save(&output.file)?,
            }
        }
        for output in [
            ledger_output.as_ref(),
            summary_output.as_ref(),
            equity_output.as_ref(),
            Some(&report_output),
        ]
        .into_iter()
        .flatten()
        {
            output.publish(false)?;
        }
        if let Some(output) = &manifest_output {
            output.publish(true)?;
        }
        println!("Report written to {}", self.output.display());
        Ok(())
    }
}

struct StagedArtifact {
    destination: PathBuf,
    directory: PathBuf,
    file: PathBuf,
    permissions: Option<fs::Permissions>,
}

impl StagedArtifact {
    fn new(path: &Path) -> Result<Self> {
        // Follow existing output symlinks, as writing directly to the output did.
        let (destination, permissions) = if path.try_exists()? {
            let path = path.canonicalize()?;
            let metadata = path.metadata()?;
            ensure!(
                metadata.is_file(),
                "Expected an output file: {}",
                path.display()
            );
            let permissions = metadata.permissions();
            ensure!(
                !permissions.readonly(),
                "Output is read-only: {}",
                path.display()
            );
            #[cfg(unix)]
            let permissions = {
                use std::os::unix::fs::PermissionsExt;
                fs::Permissions::from_mode(permissions.mode() & 0o777)
            };
            (path, Some(permissions))
        } else {
            (path.to_owned(), None)
        };
        let parent = destination
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        for _ in 0..128 {
            let n = NEXT.fetch_add(1, Ordering::Relaxed);
            let directory = parent.join(format!(".qbt-portfolio-{}-{n}", std::process::id()));
            match builder.create(&directory) {
                Ok(()) => {
                    return Ok(Self {
                        destination,
                        file: directory.join("artifact"),
                        directory,
                        permissions,
                    });
                }
                Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
                Err(error) => {
                    return Err(error).with_context(|| format!("Stage {}", path.display()));
                }
            }
        }
        anyhow::bail!("Could not find a staging directory for {}", path.display());
    }

    fn publish(&self, exclusive: bool) -> Result<()> {
        if exclusive {
            // Same filesystem, and a concurrently created manifest is never overwritten.
            fs::hard_link(&self.file, &self.destination).context("Choose a new manifest path")
        } else {
            if let Some(permissions) = &self.permissions {
                fs::set_permissions(&self.file, permissions.clone())?;
            }
            fs::rename(&self.file, &self.destination)
                .with_context(|| format!("Publish {}", self.destination.display()))
        }
    }
}

impl Drop for StagedArtifact {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.file);
        let _ = fs::remove_dir(&self.directory);
    }
}

fn open_ledger(path: &Path) -> Result<BufWriter<File>> {
    let mut writer = BufWriter::new(File::create(path)?);
    writeln!(
        writer,
        "symbol,strategy,signal_time,execution_time,side,status,price,quantity,fee,cash"
    )?;
    Ok(writer)
}

fn csv_text(value: &str) -> Cow<'_, str> {
    if value.contains([',', '"', '\r', '\n']) {
        format!("\"{}\"", value.replace('"', "\"\"")).into()
    } else {
        value.into()
    }
}

fn write_event(writer: &mut impl Write, symbol: &str, strategy: &str, e: OrderEvent) -> Result<()> {
    writeln!(
        writer,
        "{},{},{},{},{},{},{},{},{},{}",
        csv_text(symbol),
        csv_text(strategy),
        e.signal_time.to_rfc3339(),
        e.execution_time.to_rfc3339(),
        e.side,
        e.status,
        e.price,
        e.quantity,
        e.fee,
        e.cash
    )?;
    Ok(())
}
