use super::bar_rule::Condition;
use super::catalog::DEFAULT_ENTRY_AMOUNT;
use super::{BarRule, Regime, SELL_ALL, Signal, Strategy};
#[cfg(test)]
use super::{rolling_vol, sma};
use crate::data::Bar;
use std::collections::VecDeque;

#[derive(Debug, Clone, Copy)]
pub struct PortfolioView {
    pub cash: f64,
    pub position_quantity: f64,
}

pub struct BarContext<'a> {
    pub bars: &'a [Bar],
    pub index: usize,
    pub portfolio: PortfolioView,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PositionPolicy {
    Accumulate,
    Single,
}

pub trait StrategyRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal;

    fn set_schedule_offset(&mut self, _offset: usize) {}
}

struct DcaRuntime {
    interval_hours: usize,
    amount: f64,
    schedule_offset: usize,
}

impl StrategyRuntime for DcaRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        if self.interval_hours != 0
            && context
                .index
                .saturating_sub(self.schedule_offset)
                .is_multiple_of(self.interval_hours)
        {
            Signal::Buy {
                amount: self.amount,
            }
        } else {
            Signal::Hold
        }
    }

    fn set_schedule_offset(&mut self, offset: usize) {
        self.schedule_offset = offset;
    }
}

struct DipDcaRuntime {
    lookback_hours: usize,
    drop_fraction: f64,
    peaks: VecDeque<(usize, f64)>,
}

impl StrategyRuntime for DipDcaRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        let start = (context.index + 1).saturating_sub(self.lookback_hours);
        while self.peaks.front().is_some_and(|(index, _)| *index < start) {
            self.peaks.pop_front();
        }
        while self.peaks.back().is_some_and(|(_, peak)| *peak <= close) {
            self.peaks.pop_back();
        }
        self.peaks.push_back((context.index, close));
        if context.index + 1 >= self.lookback_hours
            && close <= self.peaks[0].1 * (1.0 - self.drop_fraction)
        {
            Signal::BuyReserve
        } else {
            Signal::Hold
        }
    }
}

struct SmaRuntime {
    window: usize,
    sum: f64,
    values: Vec<f64>,
}

impl SmaRuntime {
    fn new(window: usize) -> Self {
        Self {
            window,
            sum: 0.0,
            values: Vec::new(),
        }
    }

    fn push(&mut self, value: f64) -> f64 {
        let index = self.values.len();
        self.sum += value;
        self.values.push(value);
        if self.window == 0 {
            return f64::NAN;
        }
        if index >= self.window {
            self.sum -= self.values[index - self.window];
        }
        if index >= self.window - 1 {
            self.sum / self.window as f64
        } else {
            f64::NAN
        }
    }
}

struct MomentumRuntime {
    sma: SmaRuntime,
    buy_threshold: f64,
    sell_threshold: f64,
}

impl StrategyRuntime for MomentumRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let price = context.bars[context.index].close;
        let average = self.sma.push(price);
        if price > average * (1.0 + self.buy_threshold) {
            Signal::Buy {
                amount: DEFAULT_ENTRY_AMOUNT,
            }
        } else if price < average * (1.0 - self.sell_threshold) {
            Signal::Sell { amount: SELL_ALL }
        } else {
            Signal::Hold
        }
    }
}

struct RegimeRuntime {
    fast_sma: SmaRuntime,
    slow_sma: SmaRuntime,
    buy_regime: Regime,
    sell_regime: Regime,
}

impl StrategyRuntime for RegimeRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        let fast = self.fast_sma.push(close);
        let slow = self.slow_sma.push(close);
        let regime = if fast.is_nan() || slow.is_nan() {
            Regime::Sideways
        } else {
            let diff = (fast - slow) / slow;
            if diff > 0.02 {
                Regime::Bull
            } else if diff < -0.02 {
                Regime::Bear
            } else {
                Regime::Sideways
            }
        };
        if regime == self.buy_regime {
            Signal::Buy {
                amount: DEFAULT_ENTRY_AMOUNT,
            }
        } else if regime == self.sell_regime {
            Signal::Sell { amount: SELL_ALL }
        } else {
            Signal::Hold
        }
    }
}

struct VolatilityRuntime {
    window: usize,
    closes: Vec<f64>,
    returns: Vec<f64>,
    base_amount: f64,
    multiplier_max: f64,
    scale: f64,
}

impl StrategyRuntime for VolatilityRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        if let Some(previous) = self.closes.last() {
            self.returns.push((close - previous) / previous);
        }
        self.closes.push(close);
        let index = self.closes.len() - 1;
        if self.window == 0 || index < self.window {
            return Signal::Hold;
        }
        let chunk = &self.returns[index - self.window..index];
        let mean = chunk.iter().sum::<f64>() / self.window as f64;
        let variance = chunk
            .iter()
            .map(|value| (value - mean).powi(2))
            .sum::<f64>()
            / self.window as f64;
        let volatility = variance.sqrt();
        let multiplier = (volatility * self.scale).min(self.multiplier_max);
        Signal::Buy {
            amount: self.base_amount * (1.0 + multiplier),
        }
    }
}

struct BarRuleRuntime {
    condition: Condition,
    amount: f64,
}

impl StrategyRuntime for BarRuleRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let bar = &context.bars[context.index];
        let buy = match self.condition {
            Condition::CloseAboveOpen => bar.close > bar.open,
            Condition::CloseBelowOpen => bar.close < bar.open,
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

struct HoldRuntime;

impl StrategyRuntime for HoldRuntime {
    fn on_bar(&mut self, _: &BarContext<'_>) -> Signal {
        Signal::Hold
    }
}

struct BuyOnceRuntime {
    amount: f64,
}

impl StrategyRuntime for BuyOnceRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        if context.index == 0 {
            Signal::Buy {
                amount: self.amount,
            }
        } else {
            Signal::Hold
        }
    }
}

pub(crate) fn for_strategy(strategy: &Strategy) -> Box<dyn StrategyRuntime> {
    match strategy {
        Strategy::DCA {
            interval_hours,
            amount,
        } => Box::new(DcaRuntime {
            interval_hours: *interval_hours as usize,
            amount: *amount,
            schedule_offset: 0,
        }),
        Strategy::DipDCA {
            lookback_hours,
            drop_fraction,
            ..
        } => Box::new(DipDcaRuntime {
            lookback_hours: *lookback_hours,
            drop_fraction: *drop_fraction,
            peaks: VecDeque::new(),
        }),
        Strategy::MomentumSMA {
            lookback,
            buy_threshold,
            sell_threshold,
        } => Box::new(MomentumRuntime {
            sma: SmaRuntime::new(*lookback as usize),
            buy_threshold: *buy_threshold,
            sell_threshold: *sell_threshold,
        }),
        Strategy::VolAdjustedDCA {
            base_amount,
            vol_lookback,
            vol_multiplier_max,
            vol_scale,
        } => Box::new(VolatilityRuntime {
            window: *vol_lookback as usize,
            closes: Vec::new(),
            returns: Vec::new(),
            base_amount: *base_amount,
            multiplier_max: *vol_multiplier_max,
            scale: *vol_scale,
        }),
        Strategy::RegimeSwitch {
            fast_sma,
            slow_sma,
            buy_regime,
            sell_regime,
        } => Box::new(RegimeRuntime {
            fast_sma: SmaRuntime::new(*fast_sma as usize),
            slow_sma: SmaRuntime::new(*slow_sma as usize),
            buy_regime: *buy_regime,
            sell_regime: *sell_regime,
        }),
        Strategy::BarRuleV1(BarRule {
            buy_when, amount, ..
        }) => Box::new(BarRuleRuntime {
            condition: *buy_when,
            amount: *amount,
        }),
        Strategy::Custom { .. } => Box::new(HoldRuntime),
    }
}

pub(crate) fn cash_runtime() -> Box<dyn StrategyRuntime> {
    Box::new(HoldRuntime)
}

pub(crate) fn buy_and_hold_runtime(amount: f64) -> Box<dyn StrategyRuntime> {
    Box::new(BuyOnceRuntime { amount })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::PriceSeries;
    use chrono::{TimeZone, Utc};

    fn bars(closes: &[f64]) -> Vec<Bar> {
        closes
            .iter()
            .enumerate()
            .map(|(index, close)| Bar {
                timestamp: Utc.timestamp_opt(index as i64 * 3600, 0).unwrap(),
                open: close - 0.25,
                high: close + 1.0,
                low: close - 1.0,
                close: *close,
                volume: 1.0,
            })
            .collect()
    }

    fn context<'a>(bars: &'a [Bar], index: usize) -> BarContext<'a> {
        BarContext {
            bars: &bars[..=index],
            index,
            portfolio: PortfolioView {
                cash: 1000.0,
                position_quantity: 0.0,
            },
        }
    }

    #[test]
    fn streaming_indicators_match_batch_values_bit_for_bit() {
        let closes = [100.0, 100.1, 99.7, 101.3, 98.2, 102.0, 101.9, 97.4];
        for window in [0, 1, 2, 4, 9] {
            let expected = sma(&closes, window);
            let mut state = SmaRuntime::new(window);
            for (index, value) in closes.iter().enumerate() {
                let actual = state.push(*value);
                if expected[index].is_nan() {
                    assert!(actual.is_nan());
                } else {
                    assert_eq!(actual.to_bits(), expected[index].to_bits());
                }
            }

            let expected = rolling_vol(&closes, window);
            let mut state = VolatilityRuntime {
                window,
                closes: Vec::new(),
                returns: Vec::new(),
                base_amount: 1.0,
                multiplier_max: 1.0,
                scale: 10.0,
            };
            let data = bars(&closes);
            for (index, volatility) in expected.iter().enumerate() {
                let signal = state.on_bar(&context(&data, index));
                if volatility.is_nan() {
                    assert_eq!(signal, Signal::Hold);
                } else if let Signal::Buy { amount } = signal {
                    let expected_amount = 1.0 + (volatility * 10.0).min(1.0);
                    assert_eq!(amount.to_bits(), expected_amount.to_bits());
                } else {
                    panic!("expected volatility buy at {index}");
                }
            }
        }
    }

    #[test]
    fn runtimes_only_decide_from_closed_bar_prefixes() {
        let strategies = [
            Strategy::DCA {
                interval_hours: 3,
                amount: 10.0,
            },
            Strategy::DipDCA {
                daily_allocation: 10.0,
                lookback_hours: 3,
                drop_fraction: 0.05,
            },
            Strategy::MomentumSMA {
                lookback: 3,
                buy_threshold: 0.01,
                sell_threshold: 0.01,
            },
            Strategy::VolAdjustedDCA {
                base_amount: 10.0,
                vol_lookback: 3,
                vol_multiplier_max: 2.0,
                vol_scale: 10.0,
            },
            Strategy::RegimeSwitch {
                fast_sma: 2,
                slow_sma: 4,
                buy_regime: Regime::Bull,
                sell_regime: Regime::Bear,
            },
            Strategy::BarRuleV1(BarRule {
                name: "PrefixRule".into(),
                revision: 1,
                buy_when: Condition::CloseAboveOpen,
                amount: 10.0,
            }),
        ];
        let original = bars(&[100.0, 101.0, 99.0, 102.0, 98.0, 103.0]);
        for strategy in &strategies {
            for decision_index in 0..original.len() {
                let mut changed_future = original.clone();
                for bar in &mut changed_future[decision_index + 1..] {
                    bar.open *= 1.5;
                    bar.high *= 1.5;
                    bar.low *= 1.5;
                    bar.close *= 1.5;
                }
                let mut original_runtime = strategy.runtime();
                let mut changed_runtime = strategy.runtime();
                for index in 0..=decision_index {
                    let original_context = context(&original, index);
                    let changed_context = context(&changed_future, index);
                    assert_eq!(original_context.bars.len(), index + 1);
                    assert_eq!(
                        original_runtime.on_bar(&original_context),
                        changed_runtime.on_bar(&changed_context),
                        "future bar affected {} decision at {index}",
                        strategy.name()
                    );
                }
            }
        }
    }

    #[test]
    fn runtime_signals_match_batch_signals() {
        let closes = [100.0, 101.0, 99.0, 102.0, 98.0, 103.0, 104.0, 95.0];
        let data = bars(&closes);
        let series = PriceSeries {
            symbol: "TEST".into(),
            bars: data.clone(),
        };
        let strategies = [
            Strategy::DCA {
                interval_hours: 3,
                amount: 10.0,
            },
            Strategy::DipDCA {
                daily_allocation: 10.0,
                lookback_hours: 3,
                drop_fraction: 0.05,
            },
            Strategy::MomentumSMA {
                lookback: 3,
                buy_threshold: 0.01,
                sell_threshold: 0.01,
            },
            Strategy::VolAdjustedDCA {
                base_amount: 10.0,
                vol_lookback: 3,
                vol_multiplier_max: 2.0,
                vol_scale: 10.0,
            },
            Strategy::RegimeSwitch {
                fast_sma: 2,
                slow_sma: 4,
                buy_regime: Regime::Bull,
                sell_regime: Regime::Bear,
            },
            Strategy::BarRuleV1(BarRule {
                name: "PrefixRule".into(),
                revision: 1,
                buy_when: Condition::CloseAboveOpen,
                amount: 10.0,
            }),
        ];
        for strategy in &strategies {
            let expected = strategy.generate_signals(&series);
            let mut runtime = strategy.runtime();
            let actual: Vec<_> = (0..data.len())
                .map(|index| runtime.on_bar(&context(&data, index)))
                .collect();
            assert_eq!(actual, expected, "{}", strategy.name());
        }
    }
}
