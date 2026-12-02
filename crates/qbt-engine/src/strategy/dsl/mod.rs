use super::PositionPolicy;
use super::bar_rule::{BarRule, Condition};
use super::indicators::IndicatorSpec;
use serde::{Deserialize, Serialize};

mod eval;
pub(super) use eval::DslRuntime;
mod validate;
pub use validate::RuleError;

#[cfg(test)]
mod tests;

pub const SCHEMA: &str = "qbt.rule/1";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RuleDocument {
    pub schema: String,
    pub name: String,
    pub revision: u32,
    #[serde(default)]
    pub position: PositionPolicy,
    pub entry: Entry,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub exit: Option<Exit>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub when: Expr,
    pub amount: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Exit {
    pub when: Expr,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Field {
    Open,
    High,
    Low,
    #[default]
    Close,
    Volume,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Expr {
    Const {
        value: f64,
    },
    Field {
        field: Field,
        #[serde(default)]
        offset: u32,
    },
    Indicator {
        spec: IndicatorSpec,
        #[serde(default)]
        source: Field,
    },
    Add {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Sub {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Mul {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Div {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Gt {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Ge {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Lt {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Le {
        left: Box<Expr>,
        right: Box<Expr>,
    },
    And {
        args: Vec<Expr>,
    },
    Or {
        args: Vec<Expr>,
    },
    Not {
        arg: Box<Expr>,
    },
}

pub fn parse(json: &str) -> Result<RuleDocument, Vec<RuleError>> {
    let document: RuleDocument = serde_json::from_str(json).map_err(|error| {
        vec![RuleError {
            path: String::new(),
            message: error.to_string(),
        }]
    })?;
    document.validate()?;
    Ok(document)
}

pub fn format_errors(errors: Vec<RuleError>) -> anyhow::Error {
    let messages: Vec<_> = errors
        .into_iter()
        .map(|error| {
            if error.path.is_empty() {
                format!("$: {}", error.message)
            } else {
                error.to_string()
            }
        })
        .collect();
    anyhow::anyhow!(messages.join("\n"))
}

impl RuleDocument {
    pub fn warm_up(&self) -> usize {
        self.entry
            .when
            .warm_up()
            .max(self.exit.as_ref().map_or(0, |exit| exit.when.warm_up()))
    }
}

impl Expr {
    fn warm_up(&self) -> usize {
        match self {
            Self::Const { .. } => 0,
            Self::Field { offset, .. } => (*offset as usize).saturating_add(1),
            Self::Indicator { spec, .. } => spec.warm_up(),
            Self::Add { left, right }
            | Self::Sub { left, right }
            | Self::Mul { left, right }
            | Self::Div { left, right }
            | Self::Gt { left, right }
            | Self::Ge { left, right }
            | Self::Lt { left, right }
            | Self::Le { left, right } => left.warm_up().max(right.warm_up()),
            Self::And { args } | Self::Or { args } => {
                args.iter().map(Expr::warm_up).max().unwrap_or(0)
            }
            Self::Not { arg } => arg.warm_up(),
        }
    }
}

impl From<&BarRule> for RuleDocument {
    fn from(rule: &BarRule) -> Self {
        let left = Box::new(Expr::Field {
            field: Field::Close,
            offset: 0,
        });
        let right = Box::new(Expr::Field {
            field: Field::Open,
            offset: 0,
        });
        let when = match rule.buy_when {
            Condition::CloseAboveOpen => Expr::Gt { left, right },
            Condition::CloseBelowOpen => Expr::Lt { left, right },
        };
        Self {
            schema: SCHEMA.to_owned(),
            name: rule.name.clone(),
            revision: rule.revision,
            position: PositionPolicy::Accumulate,
            entry: Entry {
                when,
                amount: rule.amount,
            },
            exit: None,
        }
    }
}
