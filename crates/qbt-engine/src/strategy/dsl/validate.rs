use super::{Expr, RuleDocument, SCHEMA};
use crate::strategy::bar_rule::validate_rule_name;
use crate::strategy::indicators::IndicatorSpec;
use std::fmt;

pub(crate) const MAX_NODES: usize = 256;
pub(crate) const MAX_DEPTH: usize = 16;
pub(crate) const MAX_OFFSET: u32 = 10_000;
pub(crate) const MIN_VARIADIC_ARGS: usize = 2;
pub(crate) const MAX_VARIADIC_ARGS: usize = 16;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuleError {
    pub path: String,
    pub message: String,
}

impl fmt::Display for RuleError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.path, self.message)
    }
}

impl RuleDocument {
    pub fn validate(&self) -> Result<(), Vec<RuleError>> {
        let mut validator = Validator::default();
        if self.schema != SCHEMA {
            validator.error(
                "schema",
                format!(
                    "Unsupported rule schema '{}'; this QBT reads {SCHEMA}",
                    self.schema
                ),
            );
        }
        if let Err(error) = validate_rule_name(&self.name) {
            validator.error("name", error.to_string());
        }
        if self.revision == 0 {
            validator.error("revision", "Rule revision must be positive");
        }
        if !self.entry.amount.is_finite() || self.entry.amount <= 0.0 {
            validator.error("entry.amount", "Rule amount must be finite and positive");
        }
        validator.visit(&self.entry.when, "entry.when", 1, Type::Bool);
        if let Some(exit) = &self.exit {
            validator.visit(&exit.when, "exit.when", 1, Type::Bool);
        }
        if validator.errors.is_empty() {
            Ok(())
        } else {
            Err(validator.errors)
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Type {
    Number,
    Bool,
}

impl fmt::Display for Type {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Number => "number",
            Self::Bool => "bool",
        })
    }
}

#[derive(Default)]
struct Validator {
    errors: Vec<RuleError>,
    nodes: usize,
}

impl Validator {
    fn error(&mut self, path: impl Into<String>, message: impl Into<String>) {
        self.errors.push(RuleError {
            path: path.into(),
            message: message.into(),
        });
    }

    fn visit(&mut self, expr: &Expr, path: &str, depth: usize, expected: Type) {
        self.nodes += 1;
        if self.nodes == MAX_NODES + 1 {
            self.error(
                path,
                format!("Rule document exceeds {MAX_NODES} expression nodes"),
            );
        }
        if depth == MAX_DEPTH + 1 {
            self.error(path, format!("Expression depth exceeds {MAX_DEPTH}"));
        }
        let found = match expr {
            Expr::Const { value } => {
                if !value.is_finite() {
                    self.error(format!("{path}.value"), "Constant must be finite");
                }
                Type::Number
            }
            Expr::Field { offset, .. } => {
                if *offset > MAX_OFFSET {
                    self.error(
                        format!("{path}.offset"),
                        format!("Offset must be at most {MAX_OFFSET}"),
                    );
                }
                Type::Number
            }
            Expr::Indicator { spec, .. } => {
                if let Err(error) = spec.validate() {
                    let field = match spec {
                        IndicatorSpec::Sma { .. }
                        | IndicatorSpec::Ema { .. }
                        | IndicatorSpec::Rsi { .. }
                        | IndicatorSpec::RollingVol { .. }
                        | IndicatorSpec::RollingMax { .. } => "period",
                    };
                    self.error(format!("{path}.spec.{field}"), error.to_string());
                }
                Type::Number
            }
            Expr::Add { left, right }
            | Expr::Sub { left, right }
            | Expr::Mul { left, right }
            | Expr::Div { left, right } => {
                self.visit_numbers(left, right, path, depth);
                Type::Number
            }
            Expr::Gt { left, right }
            | Expr::Ge { left, right }
            | Expr::Lt { left, right }
            | Expr::Le { left, right } => {
                self.visit_numbers(left, right, path, depth);
                Type::Bool
            }
            Expr::And { args } | Expr::Or { args } => {
                if !(MIN_VARIADIC_ARGS..=MAX_VARIADIC_ARGS).contains(&args.len()) {
                    self.error(
                        format!("{path}.args"),
                        format!(
                            "Expected between {MIN_VARIADIC_ARGS} and {MAX_VARIADIC_ARGS} arguments"
                        ),
                    );
                }
                for (i, arg) in args.iter().enumerate() {
                    self.visit(arg, &format!("{path}.args[{i}]"), depth + 1, Type::Bool);
                }
                Type::Bool
            }
            Expr::Not { arg } => {
                self.visit(arg, &format!("{path}.arg"), depth + 1, Type::Bool);
                Type::Bool
            }
        };
        if found != expected {
            self.error(path, format!("expected {expected}, found {found}"));
        }
    }

    fn visit_numbers(&mut self, left: &Expr, right: &Expr, path: &str, depth: usize) {
        self.visit(left, &format!("{path}.left"), depth + 1, Type::Number);
        self.visit(right, &format!("{path}.right"), depth + 1, Type::Number);
    }
}
