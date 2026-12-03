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
    io::{BufWriter, Write},
    path::{Path, PathBuf},
};

use crate::manifest::{PortfolioManifest, distinct_paths};

/// Backtest multiple symbols with one shared cash account
#[derive(FromArgs)]
#[argh(subcommand, name = "portfolio")]
pub struct PortfolioArgs {
    /// portfolio specification JSON path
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
            manifest.verify(&series)?;
        }
        let mut ledger = None;
        let result = run_portfolio(spec, &series, |symbol, strategy, event| {
            if let Some(path) = &self.ledger {
                if ledger.is_none() {
                    ledger = Some(open_ledger(path)?);
                }
                write_event(ledger.as_mut().unwrap(), symbol, strategy, event)?;
            }
            Ok(())
        })?;
        if let Some(path) = &self.ledger {
            match ledger {
                Some(mut writer) => writer.flush()?,
                None => open_ledger(path)?.flush()?,
            }
        }
        let quote_currency = spec
            .legs
            .iter()
            .find_map(|leg| leg.quote_currency.as_deref());
        if let Some(path) = &self.summary {
            qbt_report::json::portfolio_summary(path, &result, quote_currency)?;
        }
        if let Some(path) = &self.equity {
            qbt_report::json::portfolio_equity(path, &result)?;
        }
        let legs = result
            .legs
            .iter()
            .zip(spec.legs.iter().map(|leg| leg.strategy.name()));
        ReportData::portfolio(&result.result, legs, quote_currency)?.write_html(&self.output)?;
        if let Some(path) = &self.save_manifest {
            match manifest {
                Some(manifest) => manifest.save(path)?,
                None => PortfolioManifest::new(spec_file.unwrap(), &series)?.save(path)?,
            }
        }
        println!("Report written to {}", self.output.display());
        Ok(())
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
