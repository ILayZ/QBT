use anyhow::{Context, Result};
use qbt_engine::backtest::{BacktestConfig, BuyBudget, ExecutionPolicy};
use qbt_engine::run::{RunSpec, builtin_strategy_for};
use qbt_engine::strategy::catalog::{STRATEGIES, parse_parameter_value_for};
use qbt_engine::strategy::{BarRule, Strategy, dsl};
use serde_json::Value;
use std::collections::HashMap;

pub(super) fn parse_execution(raw: &str) -> Result<ExecutionPolicy, String> {
    let policy: ExecutionPolicy =
        serde_json::from_str(raw).map_err(|e| format!("Invalid execution JSON: {e}"))?;
    policy.validate().map_err(|e| e.to_string())?;
    Ok(policy)
}

pub(super) struct SimulationOptions {
    pub(super) dca_interval: u32,
    pub(super) dca_amount: f64,
    pub(super) dip_lookback: usize,
    pub(super) dip_percent: f64,
    pub(super) parameters: Vec<String>,
    pub(super) config: BacktestConfig,
    pub(super) budget: BuyBudget,
}

impl SimulationOptions {
    pub(super) fn resolve(self, names: &[&str], include_benchmarks: bool) -> Result<RunSpec> {
        // CF-017: Validate positive intervals and parameters at CLI boundary
        if self.dca_interval == 0 {
            anyhow::bail!("DCA interval must be positive, got 0");
        }
        let capital = self.config.initial_capital;
        if !capital.is_finite() || capital <= 0.0 {
            anyhow::bail!("Initial capital must be positive, got {capital}");
        }
        let fee = self.config.trading_fee;
        if !(0.0..1.0).contains(&fee) {
            anyhow::bail!("Trading fee must be in [0, 1), got {fee}");
        }
        let slippage = self.config.slippage;
        if !(0.0..1.0).contains(&slippage) {
            anyhow::bail!("Slippage must be in [0, 1), got {slippage}");
        }
        anyhow::ensure!(
            self.config.risk_free_rate.is_finite(),
            "Risk-free rate must be finite"
        );

        let mut parameters = HashMap::from([
            (
                "dca_interval".to_owned(),
                serde_json::json!(self.dca_interval),
            ),
            ("dca_amount".to_owned(), serde_json::json!(self.dca_amount)),
            (
                "dip_lookback".to_owned(),
                serde_json::json!(self.dip_lookback),
            ),
            (
                "dip_percent".to_owned(),
                serde_json::json!(self.dip_percent),
            ),
        ]);
        if let Some(amount) = self.budget.entry_amount {
            parameters.insert("order_amount".to_owned(), serde_json::json!(amount));
        }
        for raw in &self.parameters {
            let (id, value) = raw
                .split_once('=')
                .ok_or_else(|| anyhow::anyhow!("--param expects key=value, got '{raw}'"))?;
            anyhow::ensure!(!id.is_empty(), "--param expects a non-empty key");
            anyhow::ensure!(
                !parameters.contains_key(&format!("__explicit_{id}")),
                "Duplicate --param '{id}'"
            );
            let value = parse_parameter_value_for(id, value, self.config.timeframe)?;
            parameters.insert(format!("__explicit_{id}"), Value::Null);
            parameters.insert(id.to_owned(), value);
        }
        if names.len() > 1 {
            for raw in &self.parameters {
                let id = raw.split_once('=').map(|(id, _)| id).unwrap_or(raw);
                anyhow::ensure!(
                    STRATEGIES
                        .iter()
                        .any(|definition| definition.supports_parameter(id)),
                    "No compared strategy declares parameter '{id}'"
                );
            }
        }
        let amount = parameters
            .get("order_amount")
            .and_then(Value::as_f64)
            .unwrap_or(self.dca_amount);
        anyhow::ensure!(
            amount.is_finite() && amount > 0.0,
            "Order amount must be positive and finite"
        );
        let budget = BuyBudget {
            entry_amount: parameters.get("order_amount").and_then(Value::as_f64),
            ..self.budget
        };
        let strategies = names
            .iter()
            .map(|name| {
                if let Some(path) = name.strip_prefix('@') {
                    anyhow::ensure!(
                        self.parameters.is_empty(),
                        "User rules do not accept --param overrides"
                    );
                    anyhow::ensure!(
                        self.budget.entry_amount.is_none(),
                        "Set amount in the rule definition"
                    );
                    let json = std::fs::read_to_string(path)
                        .with_context(|| format!("Open rule {path}"))?;
                    let value: Value =
                        serde_json::from_str(&json).context("Invalid bar rule JSON")?;
                    if value.get("schema").is_some() {
                        return Ok(Strategy::Rule(
                            dsl::parse(&json).map_err(dsl::format_errors)?,
                        ));
                    }
                    let rule: BarRule =
                        serde_json::from_str(&json).context("Invalid bar rule JSON")?;
                    rule.validate()?;
                    return Ok(Strategy::BarRuleV1(rule));
                }
                let strategy_parameters = parameters
                    .iter()
                    .filter(|(id, _)| {
                        !id.starts_with("__explicit_")
                            && (STRATEGIES
                                .iter()
                                .find(|definition| {
                                    definition.id.eq_ignore_ascii_case(name)
                                        || definition
                                            .aliases
                                            .iter()
                                            .any(|alias| alias.eq_ignore_ascii_case(name))
                                })
                                .is_some_and(|definition| definition.supports_parameter(id))
                                || (names.len() == 1
                                    && self.parameters.iter().any(|raw| {
                                        raw.split_once('=')
                                            .is_some_and(|(key, _)| key == id.as_str())
                                    })))
                    })
                    .map(|(id, value)| (id.clone(), value.clone()))
                    .collect();
                builtin_strategy_for(name, &strategy_parameters, self.config.timeframe)
            })
            .collect::<Result<Vec<_>>>()?;
        let spec = RunSpec {
            version: RunSpec::VERSION,
            strategies,
            config: self.config,
            budget,
            include_benchmarks,
        };
        spec.validate()?;
        Ok(spec)
    }
}
