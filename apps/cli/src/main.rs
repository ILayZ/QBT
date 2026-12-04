mod cli;
mod manifest;
mod progress;
mod saved_report;

use anyhow::Result;
use cli::{Cli, Command};
use qbt_engine::diagnostics::LookaheadReport;
use std::io::{self, Write};
use tracing_subscriber::EnvFilter;

fn main() -> Result<()> {
    // Initialize logging
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("qbt=info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    let cli: Cli = argh::from_env();

    match &cli.command {
        Command::InspectDataset(args) => args.execute(),
        Command::ValidateRule(args) => args.execute(),
        Command::Replay(args) => args.execute(),
        Command::Run(args) => args.execute(),
        Command::Paper(args) => args.execute(),
        Command::CheckLookahead(args) => finish_lookahead(&args.execute()?),
        Command::Portfolio(args) => args.execute(),
        Command::WalkForward(args) => args.execute(),
        Command::Search(args) => args.execute(),
        Command::SearchReport(args) => args.execute(),
        Command::Stress(args) => args.execute(),
        Command::Report(args) => args.execute(),
        Command::Strategies(args) => args.execute(),
    }
}

fn finish_lookahead(report: &LookaheadReport) -> Result<()> {
    let mut stdout = io::stdout().lock();
    serde_json::to_writer(&mut stdout, report)?;
    writeln!(stdout)?;
    stdout.flush()?;
    if report.divergence.is_some() {
        std::process::exit(3);
    }
    if report.comparisons == 0 {
        std::process::exit(4);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use qbt_engine::diagnostics::Divergence;
    use qbt_engine::strategy::Signal;

    // Run just the production output/exit handler in a child test process: the
    // shipping CLI deliberately cannot load an arbitrary custom Rust runtime.
    #[test]
    fn lookahead_divergence_exit_status() {
        const CHILD: &str = "QBT_TEST_LOOKAHEAD_EXIT_CHILD";
        if std::env::var_os(CHILD).is_some() {
            let time = "1970-01-01T00:00:00Z".parse().unwrap();
            finish_lookahead(&LookaheadReport {
                checked_prefixes: vec![2],
                comparisons: 2,
                divergence: Some(Divergence {
                    index: 1,
                    timestamp: time,
                    prefix_len: 2,
                    full: Signal::Buy { amount: 10.0 },
                    truncated: Signal::Hold,
                    node: None,
                    input_start: time,
                    input_end: time,
                }),
            })
            .unwrap();
            unreachable!("divergence must terminate the child process");
        }
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "tests::lookahead_divergence_exit_status",
                "--nocapture",
            ])
            .env(CHILD, "1")
            .output()
            .expect("run the divergence exit handler in a child");
        assert_eq!(output.status.code(), Some(3));
        let stdout = String::from_utf8_lossy(&output.stdout);
        let report: serde_json::Value =
            serde_json::from_str(stdout.lines().find(|line| line.starts_with('{')).unwrap())
                .unwrap();
        assert_eq!(report["divergence"]["index"], 1);
    }
}
