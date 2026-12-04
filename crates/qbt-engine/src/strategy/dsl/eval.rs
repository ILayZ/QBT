use super::{Expr, Field, RuleDocument};
use crate::data::Bar;
use crate::strategy::indicators::Indicator;
use crate::strategy::{BarContext, SELL_ALL, Signal, StrategyRuntime};

struct IndicatorState {
    source: Field,
    indicator: Box<dyn Indicator>,
    value: Option<f64>,
}

type Trace = Option<Vec<(String, Option<f64>)>>;
type Evaluate<T> = Box<dyn Fn(&BarContext<'_>, &[IndicatorState], &mut Trace) -> T>;

fn explain_node<T: Copy + 'static>(
    path: String,
    evaluate: Evaluate<T>,
    encode: fn(T) -> Option<f64>,
) -> Evaluate<T> {
    Box::new(move |context, states, trace| {
        let index = trace.as_mut().map(|nodes| {
            let index = nodes.len();
            nodes.push((path.clone(), None));
            index
        });
        let value = evaluate(context, states, trace);
        if let (Some(index), Some(nodes)) = (index, trace.as_mut()) {
            nodes[index].1 = encode(value);
        }
        value
    })
}

pub(in crate::strategy) struct DslRuntime {
    indicators: Vec<IndicatorState>,
    entry: Evaluate<bool>,
    exit: Option<Evaluate<bool>>,
    amount: f64,
    trace: Trace,
}

impl DslRuntime {
    pub(in crate::strategy) fn new(document: &RuleDocument) -> Self {
        let mut indicators = Vec::new();
        let entry = condition(&document.entry.when, &mut indicators, "entry.when".into());
        let exit = document
            .exit
            .as_ref()
            .map(|exit| condition(&exit.when, &mut indicators, "exit.when".into()));
        Self {
            indicators,
            entry,
            exit,
            amount: document.entry.amount,
            trace: None,
        }
    }
}

impl StrategyRuntime for DslRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        if let Some(trace) = &mut self.trace {
            trace.clear();
        }
        let bar = &context.bars[context.index];
        for state in &mut self.indicators {
            state.value = state
                .indicator
                .update(state.source.read(bar))
                .and_then(finite);
        }
        if context.portfolio.position_quantity > 0.0
            && self
                .exit
                .as_ref()
                .is_some_and(|exit| exit(context, &self.indicators, &mut self.trace))
        {
            Signal::Sell { amount: SELL_ALL }
        } else if (self.entry)(context, &self.indicators, &mut self.trace) {
            Signal::Buy {
                amount: self.amount,
            }
        } else {
            Signal::Hold
        }
    }

    fn set_explain(&mut self, enabled: bool) {
        self.trace = enabled.then(Vec::new);
    }

    fn explain(&self) -> Vec<(String, Option<f64>)> {
        self.trace.clone().unwrap_or_default()
    }
}

impl Field {
    fn read(self, bar: &Bar) -> f64 {
        match self {
            Self::Open => bar.open,
            Self::High => bar.high,
            Self::Low => bar.low,
            Self::Close => bar.close,
            Self::Volume => bar.volume,
        }
    }
}

fn finite(value: f64) -> Option<f64> {
    value.is_finite().then_some(value)
}

fn number(
    expr: &Expr,
    indicators: &mut Vec<IndicatorState>,
    path: String,
) -> Evaluate<Option<f64>> {
    let evaluate: Evaluate<Option<f64>> = match expr {
        Expr::Const { value } => {
            let value = finite(*value);
            Box::new(move |_, _, _| value)
        }
        Expr::Field { field, offset } => {
            let (field, offset) = (*field, *offset as usize);
            Box::new(move |context, _, _| {
                let index = context.index.checked_sub(offset)?;
                finite(field.read(&context.bars[index]))
            })
        }
        Expr::Indicator { spec, source } => {
            let index = indicators.len();
            indicators.push(IndicatorState {
                source: *source,
                indicator: spec.build(),
                value: None,
            });
            Box::new(move |_, states, _| states[index].value)
        }
        Expr::Add { left, right } => binary(left, right, indicators, &path, |a, b| finite(a + b)),
        Expr::Sub { left, right } => binary(left, right, indicators, &path, |a, b| finite(a - b)),
        Expr::Mul { left, right } => binary(left, right, indicators, &path, |a, b| finite(a * b)),
        Expr::Div { left, right } => binary(left, right, indicators, &path, |a, b| finite(a / b)),
        _ => Box::new(|_, _, _| None),
    };
    explain_node(path, evaluate, |v| v)
}

fn binary<T: Default + 'static>(
    left: &Expr,
    right: &Expr,
    indicators: &mut Vec<IndicatorState>,
    path: &str,
    operation: fn(f64, f64) -> T,
) -> Evaluate<T> {
    let left = number(left, indicators, format!("{path}.left"));
    let right = number(right, indicators, format!("{path}.right"));
    Box::new(move |context, states, trace| {
        match (left(context, states, trace), right(context, states, trace)) {
            (Some(a), Some(b)) => operation(a, b),
            _ => T::default(),
        }
    })
}

fn condition(expr: &Expr, indicators: &mut Vec<IndicatorState>, path: String) -> Evaluate<bool> {
    let evaluate: Evaluate<bool> = match expr {
        Expr::Gt { left, right } => binary(left, right, indicators, &path, |a, b| a > b),
        Expr::Ge { left, right } => binary(left, right, indicators, &path, |a, b| a >= b),
        Expr::Lt { left, right } => binary(left, right, indicators, &path, |a, b| a < b),
        Expr::Le { left, right } => binary(left, right, indicators, &path, |a, b| a <= b),
        Expr::And { args } | Expr::Or { args } => {
            let args: Vec<_> = args
                .iter()
                .enumerate()
                .map(|(i, arg)| condition(arg, indicators, format!("{path}.args[{i}]")))
                .collect();
            if matches!(expr, Expr::And { .. }) {
                Box::new(move |context, states, trace| {
                    args.iter().all(|arg| arg(context, states, trace))
                })
            } else {
                Box::new(move |context, states, trace| {
                    args.iter().any(|arg| arg(context, states, trace))
                })
            }
        }
        Expr::Not { arg } => {
            let arg = condition(arg, indicators, format!("{path}.arg"));
            Box::new(move |context, states, trace| !arg(context, states, trace))
        }
        _ => Box::new(|_, _, _| false),
    };
    explain_node(path, evaluate, |value| Some(if value { 1.0 } else { 0.0 }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::strategy::PortfolioView;
    use crate::strategy::dsl::parse;
    use chrono::{TimeZone, Utc};
    use serde_json::{Value, json};

    const CROSS: &str = include_str!("../../../../../examples/rules/sma-cross.json");

    fn signals(doc: &RuleDocument, closes: &[f64], positions: &[f64]) -> Vec<Signal> {
        assert_eq!(closes.len(), positions.len());
        let mut runtime = DslRuntime::new(doc);
        let mut bars = Vec::new();
        closes
            .iter()
            .zip(positions)
            .enumerate()
            .map(|(index, (&close, &position_quantity))| {
                bars.push(Bar {
                    timestamp: Utc.timestamp_opt(index as i64 * 3600, 0).unwrap(),
                    open: close,
                    high: close,
                    low: close,
                    close,
                    volume: 1.0,
                });
                runtime.on_bar(&BarContext {
                    bars: &bars,
                    index,
                    portfolio: PortfolioView {
                        cash: 1000.0,
                        position_quantity,
                    },
                })
            })
            .collect()
    }

    #[test]
    fn sma_cross_signals() {
        let doc = parse(&CROSS.replace("\"period\": 20", "\"period\": 3")).unwrap();
        let closes = [10.0, 11.0, 12.0, 11.0, 10.0];
        let buy = Signal::Buy { amount: 100.0 };
        let sell = Signal::Sell { amount: SELL_ALL };
        let hold = Signal::Hold;
        assert_eq!(
            signals(&doc, &closes, &[0.0, 0.0, 0.0, 1.0, 1.0]),
            [hold, hold, buy, sell, sell]
        );
        assert_eq!(
            signals(&doc, &closes, &[0.0; 5]),
            [hold, hold, buy, hold, hold]
        );
    }

    #[test]
    fn missing_numbers_make_comparisons_false() {
        let mut doc: Value = serde_json::from_str(CROSS).unwrap();
        let one = json!({"op":"const","value":1});
        let zero = json!({"op":"const","value":0});
        for missing in [
            json!({"op":"div","left":one,"right":zero}),
            json!({"op":"field","field":"close","offset":1}),
        ] {
            doc["entry"]["when"] =
                json!({"op":"gt", "left":{"op":"add","left":missing,"right":one}, "right":zero});
            let rule = parse(&doc.to_string()).unwrap();
            assert_eq!(signals(&rule, &[10.0], &[0.0]), [Signal::Hold]);
        }
    }

    #[test]
    fn skipped_branches_still_warm_and_exit_takes_priority() {
        let mut doc: Value = serde_json::from_str(CROSS).unwrap();
        let sma = json!({"op":"indicator","spec":{"indicator":"sma","period":3},"source":"volume"});
        let gate = json!({"op":"gt","left":{"op":"field","field":"close"},"right":{"op":"const","value":2}});
        let warmed = json!({"op":"ge","left":sma,"right":{"op":"const","value":1}});
        doc["entry"]["when"] = json!({"op":"and","args":[gate,warmed]});
        doc["exit"]["when"] = warmed;
        let rule = parse(&doc.to_string()).unwrap();
        let closes = [1.0, 2.0, 3.0];
        assert_eq!(
            signals(&rule, &closes, &[0.0; 3]),
            [Signal::Hold, Signal::Hold, Signal::Buy { amount: 100.0 }]
        );
        assert_eq!(
            signals(&rule, &closes, &[0.0, 0.0, 1.0]),
            [
                Signal::Hold,
                Signal::Hold,
                Signal::Sell { amount: SELL_ALL }
            ]
        );
    }
}
