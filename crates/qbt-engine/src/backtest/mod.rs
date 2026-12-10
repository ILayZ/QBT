pub(crate) mod execution;
mod simulation;
mod types;
mod walk_forward;

use crate::data::{Bar, PriceSeries};
use crate::strategy::{BarContext, PortfolioView, Strategy};
use anyhow::{Result, ensure};
pub use execution::{ExecutionPolicy, MinNotionalScope, Remainder};
use rayon::prelude::*;
pub(crate) use simulation::{Portfolio, Simulation, StrategyRun, calculate_metrics};
use tracing::{info, instrument};
pub(crate) use types::validate_cash_flows;
pub use types::{
    BacktestConfig, BacktestResult, BuyBudget, CashFlow, CashFlowMetrics, OrderEvent, Trade,
    TwrMethod,
};
pub use walk_forward::{
    CandidateScore, OptimizedWalkForward, SelectedTrial, WalkForwardConfig, WalkForwardResult,
    WindowBounds, WindowOptimization,
};

// Keep the target stable for subscribers selecting backtest events across modules.
const TRACE_TARGET: &str = module_path!();

#[derive(Debug, Clone, Default)]
pub struct Backtester {
    pub config: BacktestConfig,
}

impl Backtester {
    pub fn new(config: BacktestConfig) -> Self {
        Self { config }
    }

    #[instrument(skip_all)]
    pub fn run(&self, series: &PriceSeries, strategy: &Strategy) -> Result<BacktestResult> {
        self.run_with_budget(series, strategy, &BuyBudget::default(), |_| Ok(()))
    }

    pub fn run_with_budget(
        &self,
        series: &PriceSeries,
        strategy: &Strategy,
        budget: &BuyBudget,
        record: impl FnMut(OrderEvent) -> Result<()>,
    ) -> Result<BacktestResult> {
        self.run_with_bar_progress(series, strategy, budget, record, |_| {})
    }

    pub(crate) fn run_with_bar_progress(
        &self,
        series: &PriceSeries,
        strategy: &Strategy,
        budget: &BuyBudget,
        record: impl FnMut(OrderEvent) -> Result<()>,
        progress: impl FnMut(usize),
    ) -> Result<BacktestResult> {
        self.run_with_runtime(
            series,
            StrategyRun::for_strategy(strategy, self.config.timeframe)?,
            budget,
            0,
            record,
            progress,
        )
    }

    pub(crate) fn run_with_runtime(
        &self,
        series: &PriceSeries,
        run: StrategyRun<'_>,
        budget: &BuyBudget,
        trade_from: usize,
        mut record: impl FnMut(OrderEvent) -> Result<()>,
        mut progress: impl FnMut(usize),
    ) -> Result<BacktestResult> {
        budget.validate()?;
        self.config.validate_account()?;
        let timeframe = self.config.timeframe;
        series.validate_with(timeframe)?;
        ensure!(
            trade_from < series.len(),
            "Trade offset exceeds series length"
        );
        validate_cash_flows(&self.config.cash_flows, series, trade_from)?;
        let mut sim = Simulation::new(
            &self.config,
            run,
            budget,
            trade_from,
            &series.bars[trade_from],
        )?;

        info!(symbol = %series.symbol, strategy = sim.name, bars = series.len(), "Starting backtest");
        let total = series.len() - trade_from;
        sim.set_progress_total(total);
        progress(0);
        // A close signal can only fill at the following open. Mark each bar at its close.
        for signal_index in 0..series.len().saturating_sub(1) {
            sim.step(&series.bars, signal_index, &mut record)?;
            if signal_index >= trade_from {
                sim.report_progress(&mut progress);
            }
        }
        let metrics = sim.result();
        info!(
            final_value = metrics.final_value,
            total_return = metrics.total_return,
            sharpe = metrics.sharpe_ratio,
            "Backtest complete"
        );
        progress(total);
        Ok(metrics)
    }

    pub(crate) fn decision_trace(
        &self,
        bars: &[Bar],
        mut run: StrategyRun<'_>,
        budget: &BuyBudget,
    ) -> Result<Vec<crate::diagnostics::Decision>> {
        // This is a diagnostic probe, not the production causal view. The reference
        // exposes the whole input, and each independent rerun only its own prefix.
        // Execution still uses the next open inside that run's actual input.
        run.runtime.set_explain(true);
        let mut sim = Simulation::new(&self.config, run, budget, 0, &bars[0])?;
        let mut decisions = Vec::with_capacity(bars.len());
        let last = bars.len() - 1;
        for index in 0..last {
            sim.step_with_signal(
                bars,
                index,
                bars,
                |_| Ok(()),
                |signal, runtime| {
                    decisions.push(crate::diagnostics::Decision {
                        index,
                        timestamp: bars[index].timestamp,
                        signal,
                        explain: runtime.explain(),
                    });
                },
            )?;
        }
        let context = BarContext {
            bars,
            index: last,
            portfolio: PortfolioView {
                cash: sim.portfolio.cash,
                position_quantity: sim.portfolio.position_quantity,
            },
        };
        let signal = sim.runtime.on_bar(&context);
        decisions.push(crate::diagnostics::Decision {
            index: last,
            timestamp: bars[last].timestamp,
            signal,
            explain: sim.runtime.explain(),
        });
        Ok(decisions)
    }

    /// Run multiple parameter sets in parallel
    pub fn run_parallel(
        &self,
        series: &PriceSeries,
        strategies: &[Strategy],
    ) -> Result<Vec<BacktestResult>> {
        strategies.par_iter().map(|s| self.run(series, s)).collect()
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod optimization_tests;
