use anyhow::{Context, Result};
use argh::FromArgs;
use qbt_engine::data::{PriceSeries, Timeframe};
use qbt_engine::strategy::catalog::{STRATEGIES, strategy_catalog};
use qbt_engine::strategy::{BarRule, dsl};
use serde_json::{Value, json};
use std::path::PathBuf;

/// Print JSON metadata for a valid OHLCV dataset
#[derive(FromArgs)]
#[argh(subcommand, name = "inspect-dataset")]
pub struct InspectDatasetArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    pub input: PathBuf,
    /// bar timeframe (auto, 1m, 5m, 15m, 30m, 1h, 4h or 1d), defaults to 1h
    #[argh(option, default = r#""1h".to_owned()"#)]
    pub timeframe: String,
}

/// Print validation results for a legacy bar rule or qbt.rule document
#[derive(FromArgs)]
#[argh(subcommand, name = "validate-rule")]
pub struct ValidateRuleArgs {
    /// rule JSON file
    #[argh(option)]
    pub input: PathBuf,
}

impl ValidateRuleArgs {
    pub fn execute(&self) -> Result<()> {
        let text = std::fs::read_to_string(&self.input)
            .with_context(|| format!("Open rule {}", self.input.display()))?;
        let (valid, errors, warm_up) = match serde_json::from_str::<Value>(&text) {
            Err(error) => (
                false,
                vec![json!({"path": "", "message": error.to_string()})],
                Value::Null,
            ),
            Ok(value) if value.get("schema").is_some() => match dsl::parse(&text) {
                Ok(document) => (true, Vec::new(), json!(document.warm_up())),
                Err(errors) => (
                    false,
                    errors
                        .into_iter()
                        .map(|error| json!({"path": error.path, "message": error.message}))
                        .collect(),
                    Value::Null,
                ),
            },
            Ok(_) => match serde_json::from_str::<BarRule>(&text) {
                Ok(rule) => match rule.validate() {
                    Ok(()) => (true, Vec::new(), Value::Null),
                    Err(error) => (
                        false,
                        vec![json!({"path": "", "message": error.to_string()})],
                        Value::Null,
                    ),
                },
                Err(error) => (
                    false,
                    vec![json!({"path": "", "message": error.to_string()})],
                    Value::Null,
                ),
            },
        };
        println!(
            "{}",
            json!({"valid": valid, "errors": errors, "warm_up": warm_up})
        );
        if !valid {
            std::process::exit(1);
        }
        Ok(())
    }
}

impl InspectDatasetArgs {
    pub fn execute(&self) -> Result<()> {
        let symbol = "DATA".to_owned();
        let (series, timeframe) = if self.timeframe == "auto" {
            let series = PriceSeries::from_path_unvalidated(&self.input, symbol)?;
            let timeframe = Timeframe::detect(&series)?;
            series.validate_with(timeframe)?;
            (series, timeframe)
        } else {
            let timeframe = self.timeframe.parse()?;
            (
                PriceSeries::from_path_with(&self.input, symbol, timeframe)?,
                timeframe,
            )
        };
        println!(
            "{}",
            serde_json::json!({
                "schema_version": 1,
                "timeframe": timeframe,
                "row_count": series.len(),
                "start": series.bars[0].timestamp,
                "end": series.bars[series.len() - 1].timestamp,
            })
        );
        Ok(())
    }
}

/// List available strategies
#[derive(FromArgs)]
#[argh(subcommand, name = "strategies")]
pub struct StrategiesArgs {
    /// show detailed strategy parameters
    #[argh(switch)]
    pub verbose: bool,
    /// print the machine-readable strategy catalog
    #[argh(switch)]
    pub json: bool,
}

impl StrategiesArgs {
    pub fn execute(&self) -> Result<()> {
        if self.json {
            println!("{}", serde_json::to_string_pretty(&strategy_catalog())?);
            return Ok(());
        }
        println!("• User rule - pass --strategy @path/to/rule.json (see README)");
        for strategy in &STRATEGIES {
            println!("• {} - {}", strategy.id, strategy.description);
            if self.verbose {
                if !strategy.aliases.is_empty() {
                    println!("    Aliases: {}", strategy.aliases.join(", "));
                }
                let flags = strategy
                    .parameter_ids
                    .iter()
                    .map(|id| format!("--{}", id.replace('_', "-")))
                    .collect::<Vec<_>>();
                println!("    Parameters: {}", flags.join(", "));
                for (id, value) in strategy.fixed_settings() {
                    println!("    {id} = {value} (fixed)");
                }
            }
        }
        Ok(())
    }
}
