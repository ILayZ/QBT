use super::bar_rule::Condition;
use super::catalog::DEFAULT_ENTRY_AMOUNT;
use super::indicators::streaming::RollingMax;
use super::indicators::{Indicator, IndicatorSpec};
use super::{BarRule, Regime, SELL_ALL, Signal, Strategy};
use crate::data::{Bar, Timeframe};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};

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

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PositionPolicy {
    #[default]
    Accumulate,
    Single,
}

pub trait StrategyRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal;

    fn set_schedule_offset(&mut self, _offset: usize) {}

    fn set_explain(&mut self, _enabled: bool) {}

    fn explain(&self) -> Vec<(String, Option<f64>)> {
        Vec::new()
    }
}

struct DcaRuntime {
    interval_bars: usize,
    amount: f64,
    schedule_offset: usize,
}

impl StrategyRuntime for DcaRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        if self.interval_bars != 0
            && context
                .index
                .saturating_sub(self.schedule_offset)
                .is_multiple_of(self.interval_bars)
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
    peak: RollingMax,
    drop_fraction: f64,
}

impl StrategyRuntime for DipDcaRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        let Some(peak) = self.peak.update(close) else {
            return Signal::Hold;
        };
        if close <= peak * (1.0 - self.drop_fraction) {
            Signal::BuyReserve
        } else {
            Signal::Hold
        }
    }
}

struct MomentumRuntime {
    sma: Box<dyn Indicator>,
    buy_threshold: f64,
    sell_threshold: f64,
}

impl StrategyRuntime for MomentumRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let price = context.bars[context.index].close;
        let Some(average) = self.sma.update(price) else {
            return Signal::Hold;
        };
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
    fast_sma: Box<dyn Indicator>,
    slow_sma: Box<dyn Indicator>,
    buy_regime: Regime,
    sell_regime: Regime,
}

impl StrategyRuntime for RegimeRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        let fast = self.fast_sma.update(close);
        let slow = self.slow_sma.update(close);
        let regime = match (fast, slow) {
            (Some(fast), Some(slow)) => {
                let diff = (fast - slow) / slow;
                if diff > 0.02 {
                    Regime::Bull
                } else if diff < -0.02 {
                    Regime::Bear
                } else {
                    Regime::Sideways
                }
            }
            _ => Regime::Sideways,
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
    volatility: Box<dyn Indicator>,
    base_amount: f64,
    multiplier_max: f64,
    scale: f64,
}

impl StrategyRuntime for VolatilityRuntime {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        let close = context.bars[context.index].close;
        let Some(volatility) = self.volatility.update(close) else {
            return Signal::Hold;
        };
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

fn hour_based_setting(strategy: &Strategy) -> Option<(&'static str, usize, usize)> {
    match strategy {
        Strategy::DCA { interval_hours, .. } => Some(("DCA interval", *interval_hours as usize, 1)),
        Strategy::DipDCA { lookback_hours, .. } => Some(("DipDCA lookback", *lookback_hours, 2)),
        _ => None,
    }
}

pub(super) fn hour_based_bars(strategy: &Strategy, timeframe: Timeframe) -> Result<usize> {
    let Some((setting, hours, minimum)) = hour_based_setting(strategy) else {
        return Ok(0);
    };
    let seconds = (hours as u128) * 3_600;
    let bar_seconds = timeframe.seconds() as u128;
    ensure!(
        seconds.is_multiple_of(bar_seconds) && seconds >= bar_seconds,
        "{setting} of {hours} h is not a whole number of {timeframe} bars"
    );
    let bars = usize::try_from(seconds / bar_seconds).with_context(|| {
        format!("{setting} of {hours} h exceeds the supported number of {timeframe} bars")
    })?;
    ensure!(
        bars >= minimum,
        "{setting} of {hours} h must span at least {minimum} {timeframe} bars"
    );
    Ok(bars)
}

pub(super) fn for_strategy(
    strategy: &Strategy,
    timeframe: Timeframe,
) -> Result<Box<dyn StrategyRuntime>> {
    Ok(build_runtime(
        strategy,
        hour_based_bars(strategy, timeframe)?,
    ))
}

pub(super) fn for_hourly_strategy(strategy: &Strategy) -> Box<dyn StrategyRuntime> {
    let hours = hour_based_setting(strategy).map_or(0, |(_, hours, _)| hours);
    build_runtime(strategy, hours)
}

fn build_runtime(strategy: &Strategy, hour_based_bars: usize) -> Box<dyn StrategyRuntime> {
    match strategy {
        Strategy::DCA { amount, .. } => Box::new(DcaRuntime {
            interval_bars: hour_based_bars,
            amount: *amount,
            schedule_offset: 0,
        }),
        Strategy::DipDCA { drop_fraction, .. } => Box::new(DipDcaRuntime {
            peak: RollingMax::new(hour_based_bars),
            drop_fraction: *drop_fraction,
        }),
        Strategy::MomentumSMA {
            lookback,
            buy_threshold,
            sell_threshold,
        } => Box::new(MomentumRuntime {
            sma: IndicatorSpec::Sma { period: *lookback }.build(),
            buy_threshold: *buy_threshold,
            sell_threshold: *sell_threshold,
        }),
        Strategy::VolAdjustedDCA {
            base_amount,
            vol_lookback,
            vol_multiplier_max,
            vol_scale,
        } => Box::new(VolatilityRuntime {
            volatility: IndicatorSpec::RollingVol {
                period: *vol_lookback,
            }
            .build(),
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
            fast_sma: IndicatorSpec::Sma { period: *fast_sma }.build(),
            slow_sma: IndicatorSpec::Sma { period: *slow_sma }.build(),
            buy_regime: *buy_regime,
            sell_regime: *sell_regime,
        }),
        Strategy::BarRuleV1(BarRule {
            buy_when, amount, ..
        }) => Box::new(BarRuleRuntime {
            condition: *buy_when,
            amount: *amount,
        }),
        Strategy::Rule(document) => Box::new(super::dsl::DslRuntime::new(document)),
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
    use crate::strategy::indicators::{rolling_vol, sma};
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
            let mut state = IndicatorSpec::Sma {
                period: window as u32,
            }
            .build();
            for (index, value) in closes.iter().enumerate() {
                let actual = state.update(*value).unwrap_or(f64::NAN);
                if expected[index].is_nan() {
                    assert!(actual.is_nan());
                } else {
                    assert_eq!(actual.to_bits(), expected[index].to_bits());
                }
            }

            let expected = rolling_vol(&closes, window);
            let mut state = VolatilityRuntime {
                volatility: IndicatorSpec::RollingVol {
                    period: window as u32,
                }
                .build(),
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
        let rule = BarRule {
            name: "PrefixRule".into(),
            revision: 1,
            buy_when: Condition::CloseAboveOpen,
            amount: 10.0,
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
            Strategy::Rule((&rule).into()),
            Strategy::BarRuleV1(rule),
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
