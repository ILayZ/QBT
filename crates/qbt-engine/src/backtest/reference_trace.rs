//! Test-only observation of the normal simulation step, including private carry/FIFO state.
use super::*;
use crate::strategy::Signal;
use serde::Deserialize;
use serde_json::{Value, json};
use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Write};

#[derive(Deserialize)]
struct Case {
    version: u8,
    id: String,
    bars: Vec<Bar>,
    strategy: Strategy,
    budget: BuyBudget,
    config: BacktestConfig,
}

fn side(signal: Signal) -> Option<&'static str> {
    match signal {
        Signal::Hold => None,
        Signal::Buy { .. } | Signal::BuyReserve => Some("buy"),
        Signal::Sell { .. } => Some("sell"),
    }
}

fn trace(case: Case) -> Result<Value> {
    anyhow::ensure!(
        case.version == 1 && !case.bars.is_empty(),
        "invalid trace input"
    );
    let run = StrategyRun::for_strategy(&case.strategy, case.config.timeframe)?;
    let mut sim = Simulation::new(&case.config, run, &case.budget, 0, &case.bars[0])?;
    let mut rows = Vec::new();
    let mut events = Vec::new();
    for (i, bar) in case.bars.iter().enumerate() {
        let p = &sim.portfolio;
        let realized: f64 = sim.trades.iter().filter_map(|t| t.pnl).sum();
        let unrealized: f64 = p
            .lots
            .iter()
            .map(|lot| lot.quantity * (bar.close - lot.cost_per_unit))
            .sum();
        let pending = sim.model.reference_pending().map(|(side, time, remaining, retries)| {
            json!({"side": side, "time": time, "remaining": remaining, "retries": retries})
        });
        let mut row = json!({
            "timestamp": bar.timestamp.timestamp(), "cash": p.cash, "position": p.position_quantity,
            "equity": sim.equity.last().unwrap(), "realized": realized, "unrealized": unrealized,
            "reserve": sim.model.reserve(), "pending": pending, "events": std::mem::take(&mut events)
        });
        let prefix = &case.bars[..=i];
        let signal = if i + 1 == case.bars.len() {
            // Observe the last close without creating a fictitious execution bar.
            side(sim.runtime.on_bar(&BarContext {
                bars: prefix,
                index: i,
                portfolio: PortfolioView {
                    cash: p.cash,
                    position_quantity: p.position_quantity,
                },
            }))
        } else {
            let mut observed = None;
            sim.step_with_signal(&case.bars, i, prefix, |e| {
                events.push(json!({"signal_time": e.signal_time.timestamp(), "execution_time": e.execution_time.timestamp(),
                                   "side": e.side, "status": e.status, "cash": e.cash, "price": e.price,
                                   "quantity": e.quantity, "fee": e.fee}));
                Ok(())
            }, |s, _| observed = side(s))?;
            observed
        };
        row["signal"] = json!(signal);
        rows.push(row);
    }
    Ok(json!({"version":1,"id":case.id,"bars":rows}))
}

fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    payload
        .downcast_ref::<&str>()
        .map(|message| (*message).to_owned())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "non-string panic payload".to_owned())
}

#[test]
fn panic_message_keeps_str_and_string_payloads() {
    let literal = std::panic::catch_unwind(|| panic!("literal boom")).unwrap_err();
    assert_eq!(panic_message(&*literal), "literal boom");
    let formatted = std::panic::catch_unwind(|| panic!("case {} failed", 7)).unwrap_err();
    assert_eq!(panic_message(&*formatted), "case 7 failed");
    let other = std::panic::catch_unwind(|| std::panic::panic_any(7_u8)).unwrap_err();
    assert_eq!(panic_message(&*other), "non-string panic payload");
    assert_eq!(panic_message(&false), "deliberately wrong rehearsal expectation");
}

#[test]
#[ignore = "invoked by verification/reference/state_parity.py with generated inputs"]
fn export_engine_reference_states() -> Result<()> {
    let source = BufReader::new(File::open(std::env::var("QBT_REFERENCE_INPUT")?)?);
    let mut out = BufWriter::new(File::create(std::env::var("QBT_REFERENCE_OUTPUT")?)?);
    for line in source.lines() {
        let case: Case = serde_json::from_str(&line?)?;
        let id = case.id.clone();
        let result = match std::panic::catch_unwind(|| trace(case)) {
            Ok(Ok(value)) => value,
            Ok(Err(err)) => json!({"version": 1, "id": id, "error": format!("{err:#}")}),
            Err(payload) => {
                json!({"version": 1, "id": id, "error": format!("engine panicked: {}", panic_message(&*payload))})
            }
        };
        serde_json::to_writer(&mut out, &result)?;
        writeln!(out)?;
    }
    out.flush()?;
    Ok(())
}
