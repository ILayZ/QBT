pub mod backtest;
pub mod data;
pub mod metrics;
pub mod report;
pub mod run;
pub mod strategy;

#[cfg(test)]
compile_error!("REL-01 intentional negative CI probe. Do not merge this commit.");
