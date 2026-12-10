use super::options::{SimulationOptions, parse_execution};
use super::report::{ORDER_HEADER, write_order_event};
use crate::manifest::{RunManifest, distinct_paths};
use anyhow::{Context, Result, ensure};
use argh::FromArgs;
use qbt_engine::{
    backtest::{BacktestConfig, BuyBudget, ExecutionPolicy},
    data::{PriceSeries, Timeframe},
    paper::{PaperCheckpoint, PaperSession, PushOutcome},
    run::RunSpec,
    strategy::catalog::{
        DEFAULT_DCA_AMOUNT, DEFAULT_DCA_INTERVAL, DEFAULT_DIP_LOOKBACK, DEFAULT_DIP_PERCENT,
        DEFAULT_STRATEGY,
    },
};
use serde_json::json;
use std::{
    fs::{self, File, OpenOptions},
    io::{BufRead, BufReader, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
};

const BAR_HEADER: &str = "timestamp,open,high,low,close,volume";

/// Run or resume a paper session on a recorded feed
#[derive(FromArgs)]
#[argh(subcommand, name = "paper")]
pub struct PaperArgs {
    /// directory holding the checkpoint, accepted bars and order ledger
    #[argh(option)]
    session: PathBuf,
    /// recorded CSV or Parquet OHLCV bars
    #[argh(option)]
    feed: PathBuf,
    /// maximum newly accepted bars in this invocation
    #[argh(option)]
    max_bars: Option<usize>,
    /// checkpoint interval in newly accepted bars
    #[argh(option, default = "100")]
    checkpoint_every: usize,
    /// source of a new session's strategy, account and budget
    #[argh(option)]
    manifest: Option<PathBuf>,
    /// built-in strategy name or @path to a user rule JSON file
    #[argh(option)]
    strategy: Option<String>,
    /// bar timeframe (1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option)]
    timeframe: Option<Timeframe>,
    /// trailing lookback for DipDCA in hours
    #[argh(option)]
    dip_lookback: Option<usize>,
    /// percent below trailing high required by DipDCA
    #[argh(option)]
    dip_percent: Option<f64>,
    /// DCA interval in hours
    #[argh(option)]
    dca_interval: Option<u32>,
    /// DCA amount
    #[argh(option)]
    dca_amount: Option<f64>,
    /// order amount or daily DipDCA reserve allocation
    #[argh(option)]
    order_amount: Option<f64>,
    /// strategy parameter override in key=value form (repeatable)
    #[argh(option)]
    param: Vec<String>,
    /// maximum buy notional per strategy per UTC execution day
    #[argh(option)]
    daily_limit: Option<f64>,
    /// minimum order value before fees; volume-capped fills may be smaller unless the execution sets "min_notional_scope":"fill"
    #[argh(option)]
    min_notional: Option<f64>,
    /// count buy fees towards the daily limit
    #[argh(switch)]
    limit_includes_fees: bool,
    /// initial capital
    #[argh(option)]
    capital: Option<f64>,
    /// trading fee
    #[argh(option)]
    fee: Option<f64>,
    /// slippage
    #[argh(option)]
    slippage: Option<f64>,
    /// execution model as JSON
    #[argh(option, from_str_fn(parse_execution))]
    execution: Option<ExecutionPolicy>,
    /// risk-free rate (annual)
    #[argh(option)]
    risk_free: Option<f64>,
}

impl PaperArgs {
    fn has_run_flags(&self) -> bool {
        self.strategy.is_some()
            || self.timeframe.is_some()
            || self.dip_lookback.is_some()
            || self.dip_percent.is_some()
            || self.dca_interval.is_some()
            || self.dca_amount.is_some()
            || self.order_amount.is_some()
            || !self.param.is_empty()
            || self.daily_limit.is_some()
            || self.min_notional.is_some()
            || self.limit_includes_fees
            || self.capital.is_some()
            || self.fee.is_some()
            || self.slippage.is_some()
            || self.execution.is_some()
            || self.risk_free.is_some()
    }

    fn new_spec(&self) -> Result<RunSpec> {
        if let Some(path) = &self.manifest {
            ensure!(
                !self.has_run_flags(),
                "Use either --manifest or strategy/config/budget flags for a new session"
            );
            return Ok(RunManifest::load(path)?.spec);
        }
        let defaults = BacktestConfig::default();
        SimulationOptions {
            dca_interval: self.dca_interval.unwrap_or(DEFAULT_DCA_INTERVAL),
            dca_amount: self.dca_amount.unwrap_or(DEFAULT_DCA_AMOUNT),
            dip_lookback: self.dip_lookback.unwrap_or(DEFAULT_DIP_LOOKBACK),
            dip_percent: self.dip_percent.unwrap_or(DEFAULT_DIP_PERCENT),
            parameters: self.param.clone(),
            config: BacktestConfig {
                initial_capital: self.capital.unwrap_or(defaults.initial_capital),
                trading_fee: self.fee.unwrap_or(defaults.trading_fee),
                slippage: self.slippage.unwrap_or(defaults.slippage),
                risk_free_rate: self.risk_free.unwrap_or(defaults.risk_free_rate),
                execution: self.execution.clone().unwrap_or(defaults.execution),
                timeframe: self.timeframe.unwrap_or(defaults.timeframe),
                cash_flows: Vec::new(),
                ..BacktestConfig::default()
            },
            budget: BuyBudget {
                daily_limit: self.daily_limit,
                min_notional: self.min_notional,
                include_fees: self.limit_includes_fees,
                entry_amount: self.order_amount,
            },
        }
        .resolve(
            &[self.strategy.as_deref().unwrap_or(DEFAULT_STRATEGY)],
            false,
        )
    }

    pub fn execute(&self) -> Result<()> {
        ensure!(
            self.checkpoint_every > 0,
            "--checkpoint-every must be positive"
        );
        let checkpoint_path = self.session.join("session.json");
        let bars_path = self.session.join("bars.csv");
        let orders_path = self.session.join("orders.csv");
        let temporary_path = self.session.join("session.json.tmp");
        let checkpoint = if checkpoint_path.try_exists()? {
            ensure!(
                !self.has_run_flags() && self.manifest.is_none(),
                "Session already has a strategy; do not pass manifest or strategy/config/budget flags"
            );
            Some(
                serde_json::from_slice::<PaperCheckpoint>(&fs::read(&checkpoint_path)?)
                    .context("Invalid paper session checkpoint")?,
            )
        } else {
            if self.session.try_exists()? {
                ensure!(
                    fs::read_dir(&self.session)?.next().is_none(),
                    "Session directory is not empty and has no session.json"
                );
            }
            None
        };
        let feed = PriceSeries::from_path_unvalidated(&self.feed, "PAPER".into())?;
        ensure!(!feed.is_empty(), "Recorded feed has no bars");
        let new_session = checkpoint
            .is_none()
            .then(|| PaperSession::new(self.new_spec()?))
            .transpose()?;
        fs::create_dir_all(&self.session)?;
        distinct_paths(&[
            Some(&self.feed),
            self.manifest.as_deref(),
            self.strategy
                .as_deref()
                .and_then(|s| s.strip_prefix('@'))
                .map(Path::new),
            Some(&checkpoint_path),
            Some(&temporary_path),
            Some(&bars_path),
            Some(&orders_path),
        ])?;

        let (mut session, mut bars, mut orders) = if let Some(checkpoint) = &checkpoint {
            let bars = recover_log(&bars_path, BAR_HEADER, checkpoint.bars)?;
            let orders = recover_log(&orders_path, ORDER_HEADER, checkpoint.ledger_rows)?;
            let history = PriceSeries::from_csv(&bars_path, "PAPER".into())?;
            (
                PaperSession::restore(checkpoint, &history.bars)?,
                bars,
                orders,
            )
        } else {
            let session = new_session.expect("new session was validated before touching disk");
            // A zero-bar checkpoint can recover even if initialization stopped before the logs.
            save_checkpoint(&self.session, &session.checkpoint())?;
            (
                session,
                recover_log(&bars_path, BAR_HEADER, 0)?,
                recover_log(&orders_path, ORDER_HEADER, 0)?,
            )
        };

        let start = session.checkpoint();
        let strategy = start.spec.strategies[0].name();
        let mut applied = 0usize;
        let mut duplicates = 0usize;
        for bar in feed.bars {
            if self.max_bars.is_some_and(|max| applied >= max) {
                break;
            }
            if start
                .last_timestamp
                .is_some_and(|last| bar.timestamp < last)
            {
                continue;
            }
            let row = format!(
                "{},{:?},{:?},{:?},{:?},{:?}",
                bar.timestamp.to_rfc3339(),
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume
            );
            match session.push_bar(bar)? {
                PushOutcome::Duplicate => duplicates += 1,
                PushOutcome::Applied(events) => {
                    writeln!(bars, "{row}")?;
                    for event in events {
                        write_order_event(&mut orders, strategy, &event)?;
                    }
                    bars.flush()?;
                    orders.flush()?;
                    applied += 1;
                    if applied.is_multiple_of(self.checkpoint_every) {
                        persist(&self.session, &session.checkpoint(), &bars, &orders)?;
                    }
                }
            }
        }
        let final_state = session.checkpoint();
        if applied == 0 || !applied.is_multiple_of(self.checkpoint_every) {
            persist(&self.session, &final_state, &bars, &orders)?;
        }
        println!(
            "{}",
            json!({
                "applied": applied, "duplicates": duplicates, "bars": final_state.bars,
                "last_timestamp": final_state.last_timestamp, "cash": final_state.cash,
                "position_quantity": final_state.position_quantity, "equity": final_state.last_equity,
            })
        );
        Ok(())
    }
}

fn recover_log(path: &Path, header: &str, rows: usize) -> Result<File> {
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(rows == 0)
        .truncate(false)
        .open(path)
        .with_context(|| format!("Open session log {}", path.display()))?;
    let header = format!("{header}\n");
    let mut reader = BufReader::new(&mut file);
    let mut line = Vec::new();
    reader.read_until(b'\n', &mut line)?;
    if rows == 0 && line.len() < header.len() && header.as_bytes().starts_with(&line) {
        file.set_len(0)?;
        file.seek(SeekFrom::Start(0))?;
        file.write_all(header.as_bytes())?;
        return Ok(file);
    }
    ensure!(
        line == header.as_bytes(),
        "Invalid session log header in {}",
        path.display()
    );
    for _ in 0..rows {
        line.clear();
        reader.read_until(b'\n', &mut line)?;
        ensure!(
            line.last() == Some(&b'\n'),
            "Session log {} is shorter than its checkpoint",
            path.display()
        );
    }
    let end = reader.stream_position()?;
    file.set_len(end)?;
    file.seek(SeekFrom::Start(end))?;
    Ok(file)
}

fn persist(dir: &Path, state: &PaperCheckpoint, bars: &File, orders: &File) -> Result<()> {
    bars.sync_all()?;
    orders.sync_all()?;
    save_checkpoint(dir, state)
}

fn save_checkpoint(dir: &Path, state: &PaperCheckpoint) -> Result<()> {
    let temporary = dir.join("session.json.tmp");
    match fs::remove_file(&temporary) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(e.into()),
    }
    let mut file = File::create_new(&temporary)?;
    serde_json::to_writer(&mut file, state)?;
    file.write_all(b"\n")?;
    file.sync_all()?;
    drop(file);
    fs::rename(temporary, dir.join("session.json"))?;
    #[cfg(unix)]
    File::open(dir)?.sync_all()?;
    Ok(())
}
