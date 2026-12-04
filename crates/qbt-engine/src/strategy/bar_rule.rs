use super::{Signal, catalog};
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BarRule {
    pub name: String,
    pub revision: u32,
    pub buy_when: Condition,
    pub amount: f64,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Condition {
    CloseAboveOpen,
    CloseBelowOpen,
}

pub(crate) fn validate_rule_name(name: &str) -> Result<()> {
    ensure!(
        (1..=64).contains(&name.len())
            && name.starts_with(|c: char| c.is_ascii_alphabetic())
            && name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_'),
        "Rule name must start with a letter and contain up to 64 ASCII letters, digits or underscores"
    );
    let reserved = catalog::STRATEGIES.iter().any(|s| {
        s.id.eq_ignore_ascii_case(name) || s.aliases.iter().any(|a| a.eq_ignore_ascii_case(name))
    }) || [catalog::COMPARISON_ID, catalog::USER_RULE_ID, "Cash"]
        .iter()
        .any(|id| id.eq_ignore_ascii_case(name));
    ensure!(!reserved, "Rule name {name} is reserved");
    Ok(())
}

impl BarRule {
    pub fn validate(&self) -> Result<()> {
        validate_rule_name(&self.name)?;
        ensure!(self.revision > 0, "Rule revision must be positive");
        ensure!(
            self.amount.is_finite() && self.amount > 0.0,
            "Rule amount must be finite and positive"
        );
        Ok(())
    }

    pub fn signal(&self, open: f64, close: f64) -> Signal {
        let buy = match self.buy_when {
            Condition::CloseAboveOpen => close > open,
            Condition::CloseBelowOpen => close < open,
        };
        if buy {
            Signal::Buy {
                amount: self.amount,
            }
        } else {
            Signal::Hold
        }
    }
}
