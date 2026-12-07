mod inspect;
pub(crate) mod lookahead;
mod options;
mod paper;
mod portfolio;
mod replay;
mod report;
mod run;
mod search;
mod stress;
mod walk_forward;

use argh::FromArgs;
use inspect::{InspectDatasetArgs, StrategiesArgs, ValidateRuleArgs};
use replay::ReplayArgs;
use report::ReportArgs;
use run::RunArgs;
use search::{SearchArgs, SearchReportArgs};
use walk_forward::WalkForwardArgs;

/// QBT - High-performance quantitative backtesting engine
#[derive(FromArgs)]
pub struct Cli {
    /// subcommand
    #[argh(subcommand)]
    pub command: Command,
}

#[derive(FromArgs)]
#[argh(subcommand)]
pub enum Command {
    /// Run a backtest on a price series
    Run(RunArgs),
    /// Run or resume a paper session on a recorded feed
    Paper(paper::PaperArgs),
    /// Check a strategy for decisions that depend on unseen bars
    CheckLookahead(lookahead::LookaheadArgs),
    /// Backtest multiple symbols on one shared cash account
    Portfolio(portfolio::PortfolioArgs),
    /// Validate and describe an OHLCV dataset
    InspectDataset(InspectDatasetArgs),
    /// Validate a legacy bar rule or rule document
    ValidateRule(ValidateRuleArgs),
    /// Replay a saved run
    Replay(ReplayArgs),
    /// Evaluate fixed parameters across independent time windows
    WalkForward(WalkForwardArgs),
    /// Search parameter combinations for a built-in strategy
    Search(SearchArgs),
    /// Render a heatmap of saved parameter search results
    SearchReport(SearchReportArgs),
    /// Simulate cost shocks and seeded historical resamples
    Stress(stress::StressArgs),
    /// Generate HTML report
    Report(ReportArgs),
    /// List available strategies
    Strategies(StrategiesArgs),
}
