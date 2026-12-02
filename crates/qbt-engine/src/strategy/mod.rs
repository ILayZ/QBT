mod bar_rule;
pub mod catalog;
pub use bar_rule::BarRule;
#[cfg(test)]
mod dca;
#[cfg(test)]
mod dip_dca;
pub mod dsl;
pub mod indicators;
#[cfg(test)]
mod momentum_sma;
#[cfg(test)]
mod regime_switch;
mod runtime;
#[cfg(test)]
mod vol_adjusted_dca;

pub use indicators::{detect_regime, rolling_vol, sma};

use self::catalog::{
    DCA_ID, DEFAULT_VOL_SCALE, DIP_DCA_ID, MOMENTUM_SMA_ID, REGIME_SWITCH_ID, VOL_ADJUSTED_DCA_ID,
};
#[cfg(test)]
use crate::data::PriceSeries;
use crate::data::Timeframe;
use serde::{Deserialize, Serialize};
use std::fmt;

pub use runtime::{BarContext, PortfolioView, PositionPolicy, StrategyRuntime};
pub(crate) use runtime::{buy_and_hold_runtime, cash_runtime};

/// Strategy definition
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum Strategy {
    /// Dollar-cost averaging at fixed intervals
    DCA { interval_hours: u32, amount: f64 },
    /// Buy from a cash reserve on a drawdown from the trailing closing high.
    DipDCA {
        daily_allocation: f64,
        lookback_hours: usize,
        drop_fraction: f64,
    },
    /// Momentum-based (buy when price > SMA, sell when price < SMA)
    MomentumSMA {
        lookback: u32,
        buy_threshold: f64,
        sell_threshold: f64,
    },
    /// Volatility-adjusted DCA (increase buys when volatility high)
    VolAdjustedDCA {
        base_amount: f64,
        vol_lookback: u32,
        vol_multiplier_max: f64,
        #[serde(default = "default_vol_scale")]
        vol_scale: f64,
    },
    /// Regime switching (switch between buy/sell based on market regime)
    RegimeSwitch {
        fast_sma: u32,
        slow_sma: u32,
        buy_regime: Regime,
        sell_regime: Regime,
    },
    /// Version-one hourly bar comparison and fixed buy notional.
    BarRuleV1(BarRule),
    /// An executable versioned rule document.
    Rule(dsl::RuleDocument),
    /// Legacy unsupported custom strategy
    Custom {
        name: String,
        config: serde_json::Value,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Regime {
    Bull,
    Bear,
    Sideways,
}

impl fmt::Display for Regime {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        match self {
            Regime::Bull => write!(f, "Bull"),
            Regime::Bear => write!(f, "Bear"),
            Regime::Sideways => write!(f, "Sideways"),
        }
    }
}

/// Strategy signal (buy/sell/hold)
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub enum Signal {
    BuyReserve,
    Buy { amount: f64 },
    Sell { amount: f64 },
    Hold,
}

impl Signal {
    pub fn is_action(&self) -> bool {
        !matches!(self, Signal::Hold)
    }
}

fn default_vol_scale() -> f64 {
    DEFAULT_VOL_SCALE
}

/// Sentinel amount meaning "sell the entire position" (full exit).
/// The backtester treats any Sell amount >= f64::MAX / 2 as a full-position exit.
pub const SELL_ALL: f64 = f64::MAX;

impl Strategy {
    pub fn name(&self) -> &str {
        match self {
            Strategy::DCA { .. } => DCA_ID,
            Strategy::DipDCA { .. } => DIP_DCA_ID,
            Strategy::MomentumSMA { .. } => MOMENTUM_SMA_ID,
            Strategy::VolAdjustedDCA { .. } => VOL_ADJUSTED_DCA_ID,
            Strategy::RegimeSwitch { .. } => REGIME_SWITCH_ID,
            Strategy::BarRuleV1(rule) => &rule.name,
            Strategy::Rule(document) => &document.name,
            Strategy::Custom { name, .. } => name.as_str(),
        }
    }

    #[cfg(test)]
    pub(crate) fn generate_signals(&self, series: &PriceSeries) -> Vec<Signal> {
        match self {
            Strategy::DipDCA {
                lookback_hours,
                drop_fraction,
                ..
            } => dip_dca::signals(&series.closes(), *lookback_hours, *drop_fraction),
            Strategy::DCA {
                interval_hours,
                amount,
            } => dca::signals(series.len(), *interval_hours, *amount),
            Strategy::MomentumSMA {
                lookback,
                buy_threshold,
                sell_threshold,
            } => {
                momentum_sma::signals(&series.closes(), *lookback, *buy_threshold, *sell_threshold)
            }
            Strategy::VolAdjustedDCA {
                base_amount,
                vol_lookback,
                vol_multiplier_max,
                vol_scale,
            } => vol_adjusted_dca::signals(
                &series.closes(),
                *base_amount,
                *vol_lookback,
                *vol_multiplier_max,
                *vol_scale,
            ),
            Strategy::RegimeSwitch {
                fast_sma,
                slow_sma,
                buy_regime,
                sell_regime,
            } => regime_switch::signals(
                &series.closes(),
                *fast_sma,
                *slow_sma,
                *buy_regime,
                *sell_regime,
            ),
            Strategy::BarRuleV1(rule) => series
                .bars
                .iter()
                .map(|bar| rule.signal(bar.open, bar.close))
                .collect(),
            Strategy::Rule(_) => {
                let mut runtime = self.runtime();
                (0..series.len())
                    .map(|index| {
                        runtime.on_bar(&BarContext {
                            bars: &series.bars[..=index],
                            index,
                            portfolio: PortfolioView {
                                cash: 0.0,
                                position_quantity: 0.0,
                            },
                        })
                    })
                    .collect()
            }
            Strategy::Custom { .. } => {
                // Placeholder for custom strategies
                vec![Signal::Hold; series.len()]
            }
        }
    }

    pub fn runtime(&self) -> Box<dyn StrategyRuntime> {
        runtime::for_hourly_strategy(self)
    }

    pub(crate) fn runtime_for(
        &self,
        timeframe: Timeframe,
    ) -> anyhow::Result<Box<dyn StrategyRuntime>> {
        runtime::for_strategy(self, timeframe)
    }

    pub(crate) fn validate_timeframe(&self, timeframe: Timeframe) -> anyhow::Result<()> {
        runtime::hour_based_bars(self, timeframe).map(|_| ())
    }

    pub fn position_policy(&self) -> PositionPolicy {
        match self {
            Strategy::MomentumSMA { .. } | Strategy::RegimeSwitch { .. } => PositionPolicy::Single,
            Strategy::Rule(document) => document.position,
            _ => PositionPolicy::Accumulate,
        }
    }

    pub fn daily_reserve(&self) -> Option<f64> {
        match self {
            Strategy::DipDCA {
                daily_allocation, ..
            } => Some(*daily_allocation),
            _ => None,
        }
    }

    pub fn validate_runtime(&self) -> anyhow::Result<()> {
        self.validate_runtime_for(Timeframe::H1)
    }

    pub(crate) fn validate_runtime_for(&self, timeframe: Timeframe) -> anyhow::Result<()> {
        if let Strategy::DipDCA {
            daily_allocation,
            lookback_hours,
            drop_fraction,
        } = self
        {
            anyhow::ensure!(
                daily_allocation.is_finite() && *daily_allocation > 0.0,
                "Daily allocation must be finite and positive"
            );
            anyhow::ensure!(
                (!timeframe.is_hourly() || *lookback_hours >= 2)
                    && *drop_fraction > 0.0
                    && *drop_fraction < 1.0,
                "DipDCA requires at least two closes and a drop between 0 and 100 percent"
            );
        }
        if let Strategy::VolAdjustedDCA {
            base_amount,
            vol_lookback,
            vol_multiplier_max,
            vol_scale,
        } = self
        {
            anyhow::ensure!(
                base_amount.is_finite() && *base_amount > 0.0,
                "VolAdjustedDCA base amount must be finite and positive"
            );
            anyhow::ensure!(
                *vol_lookback >= 1,
                "VolAdjustedDCA volatility lookback must be at least one bar"
            );
            anyhow::ensure!(
                vol_multiplier_max.is_finite() && *vol_multiplier_max >= 0.0,
                "VolAdjustedDCA volatility multiplier maximum must be finite and non-negative"
            );
            anyhow::ensure!(
                vol_scale.is_finite() && *vol_scale >= 0.0,
                "VolAdjustedDCA volatility scale must be finite and non-negative"
            );
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::Bar;
    use chrono::{TimeZone, Utc};

    #[test]
    fn vol_adjusted_dca_spec_without_scale_defaults_to_ten() -> anyhow::Result<()> {
        let old =
            r#"{"VolAdjustedDCA":{"base_amount":1.0,"vol_lookback":30,"vol_multiplier_max":2.0}}"#;
        let strategy: Strategy = serde_json::from_str(old)?;
        assert!(
            matches!(strategy, Strategy::VolAdjustedDCA { vol_scale, .. } if vol_scale == 10.0)
        );
        Ok(())
    }

    fn make_series(prices: Vec<f64>) -> PriceSeries {
        let bars: Vec<Bar> = prices
            .iter()
            .enumerate()
            .map(|(i, p)| Bar {
                timestamp: Utc.timestamp_opt(i as i64, 0).unwrap(),
                open: *p,
                high: *p,
                low: *p,
                close: *p,
                volume: 1000.0,
            })
            .collect();
        PriceSeries {
            symbol: "TEST".into(),
            bars,
        }
    }

    #[test]
    fn test_sma() {
        let prices = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        let result = sma(&prices, 3);
        assert!(result[0].is_nan());
        assert!(result[1].is_nan());
        assert_eq!(result[2], 2.0);
        assert_eq!(result[3], 3.0);
        assert_eq!(result[4], 4.0);
    }

    #[test]
    fn test_rolling_vol() {
        let prices = vec![100.0, 110.0, 105.0, 115.0, 110.0];
        let vol = rolling_vol(&prices, 2);
        assert!(vol[0].is_nan());
        assert!(vol[1].is_nan());
        assert!(!vol[2].is_nan());
    }

    #[test]
    fn test_dca_signals() {
        let prices: Vec<f64> = (0..10).map(|i| 100.0 + i as f64).collect();
        let series = make_series(prices);
        let strat = Strategy::DCA {
            interval_hours: 3,
            amount: 50.0,
        };
        let signals = strat.generate_signals(&series);
        let buys = signals
            .iter()
            .filter(|s| matches!(s, Signal::Buy { .. }))
            .count();
        assert_eq!(buys, 4); // 0, 3, 6, 9
    }

    #[test]
    fn test_momentum_signals() {
        let prices = vec![100.0, 101.0, 102.0, 110.0, 105.0, 100.0];
        let series = make_series(prices);
        let strat = Strategy::MomentumSMA {
            lookback: 3,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        };
        let signals = strat.generate_signals(&series);
        assert_eq!(signals.len(), 6);
        // Should have at least one buy and one sell
        let buys = signals
            .iter()
            .filter(|s| matches!(s, Signal::Buy { .. }))
            .count();
        assert!(buys > 0);
    }
}
