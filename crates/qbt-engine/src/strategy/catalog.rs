use super::{Regime, Strategy};
use crate::data::Timeframe;
use anyhow::{Result, bail, ensure};
use serde::Serialize;
use serde_json::{Value, json};
use std::collections::HashMap;

pub const DEFAULT_DCA_INTERVAL: u32 = 24;
pub const DEFAULT_DCA_AMOUNT: f64 = 100.0;
pub const DEFAULT_DIP_LOOKBACK: usize = 168;
pub const DEFAULT_DIP_PERCENT: f64 = 5.0;
pub const USER_RULE_ID: &str = "UserRule";
pub const COMPARISON_ID: &str = "all";

pub(super) const DEFAULT_ENTRY_AMOUNT: f64 = 100.0;
pub(super) const DCA_ID: &str = "DCA";
pub(super) const DIP_DCA_ID: &str = "DipDCA";
pub(super) const VOL_ADJUSTED_DCA_ID: &str = "VolAdjustedDCA";
pub(super) const MOMENTUM_SMA_ID: &str = "MomentumSMA";
pub(super) const REGIME_SWITCH_ID: &str = "RegimeSwitch";
pub const DEFAULT_STRATEGY: &str = DCA_ID;

const MOMENTUM_LOOKBACK: u32 = 20;
const MOMENTUM_THRESHOLD: f64 = 0.01;
const VOL_LOOKBACK: u32 = 30;
const VOL_MULTIPLIER_MAX: f64 = 2.0;
pub(super) const DEFAULT_VOL_SCALE: f64 = 10.0;
const FAST_SMA: u32 = 10;
const SLOW_SMA: u32 = 50;
const BUY_REGIME: Regime = Regime::Bull;
const SELL_REGIME: Regime = Regime::Bear;

pub(crate) const ORDER_AMOUNT: &str = "order_amount";
const DCA_INTERVAL: &str = "dca_interval";
const DCA_AMOUNT: &str = "dca_amount";
const DIP_LOOKBACK: &str = "dip_lookback";
const DIP_PERCENT: &str = "dip_percent";

#[derive(Serialize)]
#[serde(untagged)]
enum Setting {
    Null,
    Integer(u32),
    Number(f64),
    Regime(Regime),
}

#[derive(Serialize)]
struct TunableParameter {
    id: &'static str,
    #[serde(rename = "type")]
    kind: &'static str,
    default: Setting,
    #[serde(skip_serializing_if = "Option::is_none")]
    minimum: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    maximum: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    exclusive_minimum: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    exclusive_maximum: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    allowed_values: Option<&'static [&'static str]>,
    description: &'static str,
}

#[derive(Serialize)]
struct FixedParameter {
    id: &'static str,
    default: Setting,
}

#[derive(Serialize)]
pub struct StrategyDefinition {
    pub id: &'static str,
    pub aliases: &'static [&'static str],
    pub description: &'static str,
    pub parameter_ids: &'static [&'static str],
    fixed_parameters: &'static [FixedParameter],
    tunable_parameters: &'static [TunableParameter],
}

impl StrategyDefinition {
    pub fn supports_parameter(&self, id: &str) -> bool {
        self.tunable_parameters
            .iter()
            .any(|parameter| parameter.id == id)
    }

    pub fn integer_parameter(&self, id: &str) -> bool {
        self.tunable_parameters
            .iter()
            .any(|parameter| parameter.id == id && parameter.kind == "integer")
    }

    pub fn fixed_settings(&self) -> impl Iterator<Item = (&'static str, Value)> {
        self.fixed_parameters
            .iter()
            .map(|field| (field.id, json!(field.default)))
    }
}

// This order also determines how the engine executes comparison runs.
pub const STRATEGIES: [StrategyDefinition; 5] = [
    StrategyDefinition {
        id: DCA_ID,
        aliases: &[],
        description: "Dollar-cost averaging at fixed intervals",
        parameter_ids: &[ORDER_AMOUNT, DCA_INTERVAL, DCA_AMOUNT],
        fixed_parameters: &[],
        tunable_parameters: &[
            TunableParameter {
                id: ORDER_AMOUNT,
                kind: "number",
                default: Setting::Null,
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Buy notional for each DCA signal.",
            },
            TunableParameter {
                id: DCA_INTERVAL,
                kind: "integer",
                default: Setting::Integer(DEFAULT_DCA_INTERVAL),
                minimum: Some(1.0),
                maximum: Some(u32::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Hours between DCA buy signals.",
            },
            TunableParameter {
                id: DCA_AMOUNT,
                kind: "number",
                default: Setting::Number(DEFAULT_DCA_AMOUNT),
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Fallback amount when order_amount is not set.",
            },
        ],
    },
    StrategyDefinition {
        id: DIP_DCA_ID,
        aliases: &[],
        description: "Accumulate daily cash and buy on a drawdown",
        parameter_ids: &[ORDER_AMOUNT, DCA_AMOUNT, DIP_LOOKBACK, DIP_PERCENT],
        fixed_parameters: &[],
        tunable_parameters: &[
            TunableParameter {
                id: ORDER_AMOUNT,
                kind: "number",
                default: Setting::Null,
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Daily reserve allocation for DipDCA.",
            },
            TunableParameter {
                id: DCA_AMOUNT,
                kind: "number",
                default: Setting::Number(DEFAULT_DCA_AMOUNT),
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Fallback daily reserve allocation when order_amount is not set.",
            },
            TunableParameter {
                id: DIP_LOOKBACK,
                kind: "integer",
                default: Setting::Integer(DEFAULT_DIP_LOOKBACK as u32),
                minimum: Some(2.0),
                maximum: Some(usize::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Trailing hourly closes used to find the high.",
            },
            TunableParameter {
                id: DIP_PERCENT,
                kind: "number",
                default: Setting::Number(DEFAULT_DIP_PERCENT),
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: Some(100.0),
                allowed_values: None,
                description: "Percent below the trailing high required to signal a buy.",
            },
        ],
    },
    StrategyDefinition {
        id: VOL_ADJUSTED_DCA_ID,
        aliases: &["VOLDCA"],
        description: "Increase DCA amount when volatility is high",
        parameter_ids: &[ORDER_AMOUNT, DCA_AMOUNT],
        fixed_parameters: &[
            FixedParameter {
                id: "vol_lookback",
                default: Setting::Integer(VOL_LOOKBACK),
            },
            FixedParameter {
                id: "vol_multiplier_max",
                default: Setting::Number(VOL_MULTIPLIER_MAX),
            },
            FixedParameter {
                id: "vol_scale",
                default: Setting::Number(DEFAULT_VOL_SCALE),
            },
        ],
        tunable_parameters: &[
            TunableParameter {
                id: ORDER_AMOUNT,
                kind: "number",
                default: Setting::Null,
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Daily reserve allocation; VolAdjustedDCA evaluates every hourly bar with one twenty-fourth as its base.",
            },
            TunableParameter {
                id: DCA_AMOUNT,
                kind: "number",
                default: Setting::Number(DEFAULT_DCA_AMOUNT),
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Fallback daily reserve allocation when order_amount is not set.",
            },
            TunableParameter {
                id: "vol_lookback",
                kind: "integer",
                default: Setting::Integer(VOL_LOOKBACK),
                minimum: Some(1.0),
                maximum: Some(u32::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Hourly returns used to estimate volatility.",
            },
            TunableParameter {
                id: "vol_multiplier_max",
                kind: "number",
                default: Setting::Number(VOL_MULTIPLIER_MAX),
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Maximum volatility multiplier applied to the hourly base amount.",
            },
            TunableParameter {
                id: "vol_scale",
                kind: "number",
                default: Setting::Number(DEFAULT_VOL_SCALE),
                minimum: Some(0.0),
                maximum: None,
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Multiplier from hourly volatility to the volatility adjustment, capped by vol_multiplier_max.",
            },
        ],
    },
    StrategyDefinition {
        id: MOMENTUM_SMA_ID,
        aliases: &[],
        description: "Enter above the moving average and exit below it",
        parameter_ids: &[ORDER_AMOUNT],
        fixed_parameters: &[
            FixedParameter {
                id: "lookback",
                default: Setting::Integer(MOMENTUM_LOOKBACK),
            },
            FixedParameter {
                id: "buy_threshold",
                default: Setting::Number(MOMENTUM_THRESHOLD),
            },
            FixedParameter {
                id: "sell_threshold",
                default: Setting::Number(MOMENTUM_THRESHOLD),
            },
            FixedParameter {
                id: "default_entry_amount",
                default: Setting::Number(DEFAULT_ENTRY_AMOUNT),
            },
        ],
        tunable_parameters: &[
            TunableParameter {
                id: ORDER_AMOUNT,
                kind: "number",
                default: Setting::Null,
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Entry notional override.",
            },
            TunableParameter {
                id: "lookback",
                kind: "integer",
                default: Setting::Integer(MOMENTUM_LOOKBACK),
                minimum: Some(2.0),
                maximum: Some(u32::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Hourly closes used to calculate the moving average.",
            },
            TunableParameter {
                id: "buy_threshold",
                kind: "number",
                default: Setting::Number(MOMENTUM_THRESHOLD),
                minimum: Some(0.0),
                maximum: None,
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Relative premium over the moving average required to buy.",
            },
            TunableParameter {
                id: "sell_threshold",
                kind: "number",
                default: Setting::Number(MOMENTUM_THRESHOLD),
                minimum: Some(0.0),
                maximum: None,
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Relative discount below the moving average required to sell.",
            },
        ],
    },
    StrategyDefinition {
        id: REGIME_SWITCH_ID,
        aliases: &[],
        description: "Switch positions based on market regime detection",
        parameter_ids: &[ORDER_AMOUNT],
        fixed_parameters: &[
            FixedParameter {
                id: "fast_sma",
                default: Setting::Integer(FAST_SMA),
            },
            FixedParameter {
                id: "slow_sma",
                default: Setting::Integer(SLOW_SMA),
            },
            FixedParameter {
                id: "buy_regime",
                default: Setting::Regime(BUY_REGIME),
            },
            FixedParameter {
                id: "sell_regime",
                default: Setting::Regime(SELL_REGIME),
            },
            FixedParameter {
                id: "default_entry_amount",
                default: Setting::Number(DEFAULT_ENTRY_AMOUNT),
            },
        ],
        tunable_parameters: &[
            TunableParameter {
                id: ORDER_AMOUNT,
                kind: "number",
                default: Setting::Null,
                minimum: None,
                maximum: None,
                exclusive_minimum: Some(0.0),
                exclusive_maximum: None,
                allowed_values: None,
                description: "Entry notional override.",
            },
            TunableParameter {
                id: "fast_sma",
                kind: "integer",
                default: Setting::Integer(FAST_SMA),
                minimum: Some(1.0),
                maximum: Some(u32::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Fast moving-average window in hours.",
            },
            TunableParameter {
                id: "slow_sma",
                kind: "integer",
                default: Setting::Integer(SLOW_SMA),
                minimum: Some(1.0),
                maximum: Some(u32::MAX as f64),
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: None,
                description: "Slow moving-average window in hours.",
            },
            TunableParameter {
                id: "buy_regime",
                kind: "enum",
                default: Setting::Regime(BUY_REGIME),
                minimum: None,
                maximum: None,
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: Some(&["Bull", "Bear", "Sideways"]),
                description: "Market regime that triggers a buy.",
            },
            TunableParameter {
                id: "sell_regime",
                kind: "enum",
                default: Setting::Regime(SELL_REGIME),
                minimum: None,
                maximum: None,
                exclusive_minimum: None,
                exclusive_maximum: None,
                allowed_values: Some(&["Bull", "Bear", "Sideways"]),
                description: "Market regime that triggers a sell.",
            },
        ],
    },
];

/// Strategy IDs in canonical execution order.
pub const BUILTINS: [&str; STRATEGIES.len()] = {
    let mut names = [""; STRATEGIES.len()];
    let mut i = 0;
    while i < STRATEGIES.len() {
        names[i] = STRATEGIES[i].id;
        i += 1;
    }
    names
};

/// Metadata for the current build's runnable strategies and their CLI options.
pub fn strategy_catalog() -> Value {
    json!({
        "version": 1,
        "default_strategy": DEFAULT_STRATEGY,
        "comparison_id": COMPARISON_ID,
        "user_rule_id": USER_RULE_ID,
        "rule_document": crate::strategy::dsl::catalog(),
        "strategies": STRATEGIES,
        "parameters": [
            {
                "id": ORDER_AMOUNT,
                "label": "Order amount",
                "description": "Entry notional, or daily reserve allocation for DipDCA. VolAdjustedDCA uses one twenty-fourth as the hourly base.",
                "type": "number",
                "default": null,
                "exclusive_minimum": 0,
                "advanced": false,
            },
            {
                "id": DCA_INTERVAL,
                "label": "DCA interval (hours)",
                "description": "Hours between DCA buy signals.",
                "type": "integer",
                "default": DEFAULT_DCA_INTERVAL,
                "minimum": 1,
                "maximum": u32::MAX,
                "advanced": true,
            },
            {
                "id": DCA_AMOUNT,
                "label": "DCA amount",
                "description": "Fallback amount for DCA, DipDCA and VolAdjustedDCA when Order amount is blank.",
                "type": "number",
                "default": DEFAULT_DCA_AMOUNT,
                "exclusive_minimum": 0,
                "advanced": true,
            },
            {
                "id": DIP_LOOKBACK,
                "label": "DipDCA lookback (hours)",
                "description": "Trailing hourly closes used to find the high.",
                "type": "integer",
                "default": DEFAULT_DIP_LOOKBACK,
                "minimum": 2,
                "advanced": true,
            },
            {
                "id": DIP_PERCENT,
                "label": "DipDCA drop (%)",
                "description": "Percent below the trailing high required to signal a buy.",
                "type": "number",
                "default": DEFAULT_DIP_PERCENT,
                "exclusive_minimum": 0,
                "exclusive_maximum": 100,
                "advanced": true,
            },
        ],
    })
}

fn validate_value(parameter: &TunableParameter, value: &Value, timeframe: Timeframe) -> Result<()> {
    if value.is_null() && matches!(parameter.default, Setting::Null) {
        return Ok(());
    }
    let number = match parameter.kind {
        "integer" => {
            let integer = value.as_u64().ok_or_else(|| {
                anyhow::anyhow!("Parameter '{}' must be an integer", parameter.id)
            })?;
            integer as f64
        }
        "number" => {
            let number = value
                .as_f64()
                .ok_or_else(|| anyhow::anyhow!("Parameter '{}' must be a number", parameter.id))?;
            ensure!(
                number.is_finite(),
                "Parameter '{}' must be finite",
                parameter.id
            );
            number
        }
        "enum" => {
            let choice = value.as_str().ok_or_else(|| {
                anyhow::anyhow!("Parameter '{}' must be a string enum value", parameter.id)
            })?;
            ensure!(
                parameter
                    .allowed_values
                    .is_some_and(|values| values.contains(&choice)),
                "Invalid value '{choice}' for parameter '{}'; allowed values: {}",
                parameter.id,
                parameter.allowed_values.unwrap().join(", ")
            );
            return Ok(());
        }
        _ => bail!(
            "Unsupported type '{}' for parameter '{}'",
            parameter.kind,
            parameter.id
        ),
    };
    let minimum = if parameter.id == DIP_LOOKBACK && timeframe.seconds() < Timeframe::H1.seconds() {
        Some(1.0)
    } else {
        parameter.minimum
    };
    if let Some(minimum) = minimum {
        ensure!(
            number >= minimum,
            "Parameter '{}' must be at least {minimum}",
            parameter.id
        );
    }
    if let Some(maximum) = parameter.maximum {
        ensure!(
            number <= maximum,
            "Parameter '{}' must be at most {maximum}",
            parameter.id
        );
    }
    if let Some(minimum) = parameter.exclusive_minimum {
        ensure!(
            number > minimum,
            "Parameter '{}' must be greater than {minimum}",
            parameter.id
        );
    }
    if let Some(maximum) = parameter.exclusive_maximum {
        ensure!(
            number < maximum,
            "Parameter '{}' must be less than {maximum}",
            parameter.id
        );
    }
    Ok(())
}

pub fn parse_parameter_value(id: &str, raw: &str) -> Result<Value> {
    parse_parameter_value_for(id, raw, Timeframe::H1)
}

pub fn parse_parameter_value_for(id: &str, raw: &str, timeframe: Timeframe) -> Result<Value> {
    let parameter = STRATEGIES
        .iter()
        .flat_map(|definition| definition.tunable_parameters)
        .find(|parameter| parameter.id == id)
        .ok_or_else(|| anyhow::anyhow!("Unknown strategy parameter '{id}'"))?;
    let value = match parameter.kind {
        "integer" => json!(
            raw.parse::<u64>()
                .map_err(|_| { anyhow::anyhow!("Parameter '{id}' must be an integer") })?
        ),
        "number" => {
            let number = raw
                .parse::<f64>()
                .map_err(|_| anyhow::anyhow!("Parameter '{id}' must be a number"))?;
            ensure!(number.is_finite(), "Parameter '{id}' must be finite");
            json!(number)
        }
        "enum" => json!(raw),
        _ => bail!("Unsupported type '{}' for parameter '{id}'", parameter.kind),
    };
    validate_value(parameter, &value, timeframe)?;
    Ok(value)
}

pub fn builtin_strategy(name: &str, parameters: &HashMap<String, Value>) -> Result<Strategy> {
    builtin_strategy_for(name, parameters, Timeframe::H1)
}

pub fn builtin_strategy_for(
    name: &str,
    parameters: &HashMap<String, Value>,
    timeframe: Timeframe,
) -> Result<Strategy> {
    let definition = STRATEGIES
        .iter()
        .find(|definition| {
            definition.id.eq_ignore_ascii_case(name)
                || definition
                    .aliases
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(name))
        })
        .ok_or_else(|| anyhow::anyhow!("Unknown strategy: {name}"))?;
    for (id, value) in parameters {
        let parameter = definition
            .tunable_parameters
            .iter()
            .find(|parameter| parameter.id == id)
            .ok_or_else(|| {
                anyhow::anyhow!(
                    "Strategy '{}' does not declare parameter '{id}'",
                    definition.id
                )
            })?;
        validate_value(parameter, value, timeframe)?;
    }
    let values = definition
        .tunable_parameters
        .iter()
        .map(|parameter| {
            let value = parameters
                .get(parameter.id)
                .cloned()
                .unwrap_or(serde_json::to_value(&parameter.default)?);
            Ok::<_, anyhow::Error>((parameter.id, value))
        })
        .collect::<Result<HashMap<_, _>>>()?;
    let get = |id: &str| &values[id];
    let integer = |id: &str| -> Result<u32> {
        get(id)
            .as_u64()
            .and_then(|value| u32::try_from(value).ok())
            .ok_or_else(|| {
                anyhow::anyhow!("Parameter '{id}' must fit in an unsigned 32-bit integer")
            })
    };
    let number = |id: &str| -> Result<f64> {
        get(id)
            .as_f64()
            .ok_or_else(|| anyhow::anyhow!("Parameter '{id}' must be a number"))
    };
    let regime = |id: &str| -> Result<Regime> {
        match get(id).as_str() {
            Some("Bull") => Ok(Regime::Bull),
            Some("Bear") => Ok(Regime::Bear),
            Some("Sideways") => Ok(Regime::Sideways),
            _ => bail!("Invalid regime value for parameter '{id}'"),
        }
    };
    let order_amount = get(ORDER_AMOUNT).as_f64();
    Ok(match definition.id {
        DCA_ID => Strategy::DCA {
            interval_hours: integer(DCA_INTERVAL)?,
            amount: order_amount.unwrap_or(number(DCA_AMOUNT)?),
        },
        DIP_DCA_ID => Strategy::DipDCA {
            daily_allocation: order_amount.unwrap_or(number(DCA_AMOUNT)?),
            lookback_hours: get(DIP_LOOKBACK)
                .as_u64()
                .and_then(|value| usize::try_from(value).ok())
                .ok_or_else(|| {
                    anyhow::anyhow!(
                        "Parameter '{DIP_LOOKBACK}' exceeds this platform's usize range"
                    )
                })?,
            drop_fraction: number(DIP_PERCENT)? / 100.0,
        },
        VOL_ADJUSTED_DCA_ID => Strategy::VolAdjustedDCA {
            base_amount: match order_amount {
                Some(amount) => amount / f64::from(timeframe.bars_per_day()),
                None => number(DCA_AMOUNT)?,
            },
            vol_lookback: integer("vol_lookback")?,
            vol_multiplier_max: number("vol_multiplier_max")?,
            vol_scale: number("vol_scale")?,
        },
        MOMENTUM_SMA_ID => Strategy::MomentumSMA {
            lookback: integer("lookback")?,
            buy_threshold: number("buy_threshold")?,
            sell_threshold: number("sell_threshold")?,
        },
        REGIME_SWITCH_ID => Strategy::RegimeSwitch {
            fast_sma: integer("fast_sma")?,
            slow_sma: integer("slow_sma")?,
            buy_regime: regime("buy_regime")?,
            sell_regime: regime("sell_regime")?,
        },
        _ => unreachable!("catalog definitions map to built-in strategy variants"),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalog_ids_and_aliases_resolve_to_the_same_strategies() -> Result<()> {
        assert_eq!(
            BUILTINS,
            [
                "DCA",
                "DipDCA",
                "VolAdjustedDCA",
                "MomentumSMA",
                "RegimeSwitch"
            ]
        );
        let resolve = |name: &str| builtin_strategy(name, &HashMap::new());
        for definition in &STRATEGIES {
            let expected = serde_json::to_value(resolve(definition.id)?)?;
            for name in std::iter::once(&definition.id).chain(definition.aliases) {
                let strategy = resolve(&name.to_ascii_lowercase())?;
                assert_eq!(strategy.name(), definition.id);
                assert_eq!(serde_json::to_value(strategy)?, expected);
            }
        }
        assert!(resolve("Custom").is_err());
        assert!(resolve(COMPARISON_ID).is_err());
        Ok(())
    }

    #[test]
    fn typed_parameters_override_defaults_and_validate() -> Result<()> {
        let parameters = HashMap::from([
            ("lookback".to_owned(), json!(30)),
            ("buy_threshold".to_owned(), json!(0.02)),
            ("sell_threshold".to_owned(), json!(0.015)),
        ]);
        assert!(matches!(
            builtin_strategy(MOMENTUM_SMA_ID, &parameters)?,
            Strategy::MomentumSMA {
                lookback: 30,
                buy_threshold: 0.02,
                sell_threshold: 0.015
            }
        ));
        assert!(parse_parameter_value("lookback", "0").is_err());
        assert!(parse_parameter_value("lookback", "1.5").is_err());
        assert!(parse_parameter_value("dip_lookback", "1").is_err());
        assert!(parse_parameter_value("dip_lookback", "2").is_ok());
        assert!(parse_parameter_value("unknown", "1").is_err());
        assert!(parse_parameter_value("buy_regime", "Sideways").is_ok());
        assert!(parse_parameter_value("buy_regime", "unknown").is_err());
        assert!(
            builtin_strategy("DCA", &HashMap::from([("lookback".to_owned(), json!(30))])).is_err()
        );
        Ok(())
    }

    #[test]
    fn resolves_hour_based_settings_for_the_selected_timeframe() -> Result<()> {
        let parameters = HashMap::from([(ORDER_AMOUNT.to_owned(), json!(96.0))]);
        assert!(matches!(
            builtin_strategy(VOL_ADJUSTED_DCA_ID, &parameters)?,
            Strategy::VolAdjustedDCA {
                base_amount: 4.0,
                ..
            }
        ));
        assert!(matches!(
            builtin_strategy_for(VOL_ADJUSTED_DCA_ID, &parameters, Timeframe::M15)?,
            Strategy::VolAdjustedDCA {
                base_amount: 1.0,
                ..
            }
        ));

        let lookback = parse_parameter_value_for(DIP_LOOKBACK, "1", Timeframe::M15)?;
        let parameters = HashMap::from([(DIP_LOOKBACK.to_owned(), lookback)]);
        assert!(matches!(
            builtin_strategy_for(DIP_DCA_ID, &parameters, Timeframe::M15)?,
            Strategy::DipDCA {
                lookback_hours: 1,
                ..
            }
        ));
        Ok(())
    }
}
