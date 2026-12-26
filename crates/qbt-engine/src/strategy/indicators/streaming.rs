use anyhow::ensure;
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;

pub(crate) const MIN_INDICATOR_PERIOD: u32 = 1;
pub(crate) const MAX_INDICATOR_PERIOD: u32 = 100_000;

pub trait Indicator: Send {
    /// Feed the next closed input. Returns None until warmed up.
    fn update(&mut self, value: f64) -> Option<f64>;
    /// Return to the freshly constructed state.
    fn reset(&mut self);
    /// Inputs required before the first Some. usize::MAX when the period is 0.
    fn warm_up(&self) -> usize;
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(tag = "indicator", rename_all = "snake_case", deny_unknown_fields)]
pub enum IndicatorSpec {
    Sma { period: u32 },
    Ema { period: u32 },
    Rsi { period: u32 },
    RollingVol { period: u32 },
    RollingMax { period: u32 },
}

impl IndicatorSpec {
    pub fn build(&self) -> Box<dyn Indicator> {
        match *self {
            Self::Sma { period } => Box::new(Sma::new(period as usize)),
            Self::Ema { period } => Box::new(Ema::new(period as usize)),
            Self::Rsi { period } => Box::new(Rsi::new(period as usize)),
            Self::RollingVol { period } => Box::new(RollingVol::new(period as usize)),
            Self::RollingMax { period } => Box::new(RollingMax::new(period as usize)),
        }
    }

    pub fn warm_up(&self) -> usize {
        self.build().warm_up()
    }

    pub fn validate(&self) -> anyhow::Result<()> {
        let period = match *self {
            Self::Sma { period }
            | Self::Ema { period }
            | Self::Rsi { period }
            | Self::RollingVol { period }
            | Self::RollingMax { period } => period,
        };
        ensure!(
            (MIN_INDICATOR_PERIOD..=MAX_INDICATOR_PERIOD).contains(&period),
            "{} period must be between {} and {}",
            self.id(),
            MIN_INDICATOR_PERIOD,
            MAX_INDICATOR_PERIOD,
        );
        Ok(())
    }

    pub fn id(&self) -> &'static str {
        match self {
            Self::Sma { .. } => "sma",
            Self::Ema { .. } => "ema",
            Self::Rsi { .. } => "rsi",
            Self::RollingVol { .. } => "rolling_vol",
            Self::RollingMax { .. } => "rolling_max",
        }
    }
}

fn warm_up_for(period: usize, inputs: usize) -> usize {
    if period == 0 { usize::MAX } else { inputs }
}

struct Sma {
    period: usize,
    sum: f64,
    values: VecDeque<f64>,
}

impl Sma {
    fn new(period: usize) -> Self {
        Self {
            period,
            sum: 0.0,
            values: VecDeque::new(),
        }
    }
}

impl Indicator for Sma {
    fn update(&mut self, value: f64) -> Option<f64> {
        if self.period == 0 {
            return None;
        }
        self.sum += value;
        self.values.push_back(value);
        if self.values.len() > self.period
            && let Some(oldest) = self.values.pop_front()
        {
            self.sum -= oldest;
        }
        (self.values.len() == self.period).then_some(self.sum / self.period as f64)
    }

    fn reset(&mut self) {
        self.sum = 0.0;
        self.values.clear();
    }

    fn warm_up(&self) -> usize {
        warm_up_for(self.period, self.period)
    }
}

struct Ema {
    period: usize,
    alpha: f64,
    count: usize,
    seed_sum: f64,
    current: Option<f64>,
}

impl Ema {
    fn new(period: usize) -> Self {
        Self {
            period,
            alpha: 2.0 / (period as f64 + 1.0),
            count: 0,
            seed_sum: 0.0,
            current: None,
        }
    }
}

impl Indicator for Ema {
    fn update(&mut self, value: f64) -> Option<f64> {
        if self.period == 0 {
            return None;
        }
        if let Some(previous) = self.current {
            let next = previous + self.alpha * (value - previous);
            self.current = Some(next);
            return Some(next);
        }
        self.count += 1;
        self.seed_sum += value;
        if self.count < self.period {
            return None;
        }
        let seed = self.seed_sum / self.period as f64;
        self.current = Some(seed);
        Some(seed)
    }

    fn reset(&mut self) {
        self.count = 0;
        self.seed_sum = 0.0;
        self.current = None;
    }

    fn warm_up(&self) -> usize {
        warm_up_for(self.period, self.period)
    }
}

struct Rsi {
    period: usize,
    previous: Option<f64>,
    changes: usize,
    seed_gain: f64,
    seed_loss: f64,
    avg_gain: f64,
    avg_loss: f64,
}

impl Rsi {
    fn new(period: usize) -> Self {
        Self {
            period,
            previous: None,
            changes: 0,
            seed_gain: 0.0,
            seed_loss: 0.0,
            avg_gain: 0.0,
            avg_loss: 0.0,
        }
    }
}

impl Indicator for Rsi {
    fn update(&mut self, value: f64) -> Option<f64> {
        if self.period == 0 {
            return None;
        }
        let previous = self.previous.replace(value)?;
        let change = value - previous;
        let gain = change.max(0.0);
        let loss = (-change).max(0.0);
        let period = self.period as f64;
        self.changes += 1;
        if self.changes <= self.period {
            self.seed_gain += gain;
            self.seed_loss += loss;
            if self.changes < self.period {
                return None;
            }
            self.avg_gain = self.seed_gain / period;
            self.avg_loss = self.seed_loss / period;
        } else {
            self.avg_gain = (self.avg_gain * (period - 1.0) + gain) / period;
            self.avg_loss = (self.avg_loss * (period - 1.0) + loss) / period;
        }
        Some(if self.avg_loss == 0.0 {
            if self.avg_gain > 0.0 { 100.0 } else { 50.0 }
        } else {
            100.0 - 100.0 / (1.0 + self.avg_gain / self.avg_loss)
        })
    }

    fn reset(&mut self) {
        *self = Self::new(self.period);
    }

    fn warm_up(&self) -> usize {
        warm_up_for(self.period, self.period + 1)
    }
}

struct RollingVol {
    period: usize,
    previous: Option<f64>,
    returns: VecDeque<f64>,
}

impl RollingVol {
    fn new(period: usize) -> Self {
        Self {
            period,
            previous: None,
            returns: VecDeque::new(),
        }
    }
}

impl Indicator for RollingVol {
    fn update(&mut self, value: f64) -> Option<f64> {
        if self.period == 0 {
            return None;
        }
        if let Some(previous) = self.previous {
            self.returns.push_back((value - previous) / previous);
            if self.returns.len() > self.period {
                self.returns.pop_front();
            }
        }
        self.previous = Some(value);
        if self.returns.len() < self.period {
            return None;
        }
        let mean = self.returns.iter().sum::<f64>() / self.period as f64;
        let variance = self
            .returns
            .iter()
            .map(|value| (value - mean).powi(2))
            .sum::<f64>()
            / self.period as f64;
        Some(variance.sqrt())
    }

    fn reset(&mut self) {
        self.previous = None;
        self.returns.clear();
    }

    fn warm_up(&self) -> usize {
        warm_up_for(self.period, self.period + 1)
    }
}

pub(in crate::strategy) struct RollingMax {
    period: usize,
    count: usize,
    peaks: VecDeque<(usize, f64)>,
}

impl RollingMax {
    pub(in crate::strategy) fn new(period: usize) -> Self {
        Self {
            period,
            count: 0,
            peaks: VecDeque::new(),
        }
    }
}

impl Indicator for RollingMax {
    fn update(&mut self, value: f64) -> Option<f64> {
        if self.period == 0 {
            return None;
        }
        let index = self.count;
        self.count += 1;
        let start = self.count.saturating_sub(self.period);
        while self.peaks.front().is_some_and(|(i, _)| *i < start) {
            self.peaks.pop_front();
        }
        while self.peaks.back().is_some_and(|(_, peak)| *peak <= value) {
            self.peaks.pop_back();
        }
        self.peaks.push_back((index, value));
        if self.count < self.period {
            return None;
        }
        self.peaks.front().map(|(_, peak)| *peak)
    }

    fn reset(&mut self) {
        self.count = 0;
        self.peaks.clear();
    }

    fn warm_up(&self) -> usize {
        warm_up_for(self.period, self.period)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::strategy::indicators::{rolling_vol, sma};

    const CLOSES: [f64; 8] = [100.0, 100.1, 99.7, 101.3, 98.2, 102.0, 101.9, 97.4];

    fn all_specs(period: u32) -> Vec<IndicatorSpec> {
        vec![
            IndicatorSpec::Sma { period },
            IndicatorSpec::Ema { period },
            IndicatorSpec::Rsi { period },
            IndicatorSpec::RollingVol { period },
            IndicatorSpec::RollingMax { period },
        ]
    }

    fn run(spec: &IndicatorSpec, values: &[f64]) -> Vec<Option<f64>> {
        let mut indicator = spec.build();
        values
            .iter()
            .map(|value| indicator.update(*value))
            .collect()
    }

    #[test]
    fn sma_hand_vector() {
        assert_eq!(
            run(
                &IndicatorSpec::Sma { period: 3 },
                &[1.0, 2.0, 3.0, 4.0, 5.0]
            ),
            vec![None, None, Some(2.0), Some(3.0), Some(4.0)]
        );
    }

    #[test]
    fn ema_hand_vector() {
        assert_eq!(
            run(
                &IndicatorSpec::Ema { period: 3 },
                &[1.0, 2.0, 3.0, 4.0, 5.0]
            ),
            vec![None, None, Some(2.0), Some(3.0), Some(4.0)]
        );
    }

    #[test]
    fn rsi_hand_vector() {
        assert_eq!(
            run(&IndicatorSpec::Rsi { period: 2 }, &[1.0, 2.0, 3.0, 2.0]),
            vec![None, None, Some(100.0), Some(50.0)]
        );
    }

    #[test]
    fn rsi_flat_prices_is_50() {
        assert_eq!(
            run(&IndicatorSpec::Rsi { period: 2 }, &[5.0, 5.0, 5.0, 5.0]),
            vec![None, None, Some(50.0), Some(50.0)]
        );
    }

    #[test]
    fn rolling_max_window() {
        assert_eq!(
            run(
                &IndicatorSpec::RollingMax { period: 2 },
                &[3.0, 1.0, 2.0, 5.0, 4.0]
            ),
            vec![None, Some(3.0), Some(2.0), Some(5.0), Some(5.0)]
        );
    }

    #[test]
    fn rolling_vol_matches_batch_bits() {
        for period in [1usize, 2, 4, 9] {
            let expected = rolling_vol(&CLOSES, period);
            let actual = run(
                &IndicatorSpec::RollingVol {
                    period: period as u32,
                },
                &CLOSES,
            );
            for (index, (actual, expected)) in actual.iter().zip(&expected).enumerate() {
                match actual {
                    Some(value) => assert_eq!(
                        value.to_bits(),
                        expected.to_bits(),
                        "period {period} index {index}"
                    ),
                    None => assert!(expected.is_nan(), "period {period} index {index}"),
                }
            }
        }
    }

    #[test]
    fn sma_streaming_matches_batch_bits() {
        for period in [1usize, 2, 4, 9] {
            let expected = sma(&CLOSES, period);
            let actual = run(
                &IndicatorSpec::Sma {
                    period: period as u32,
                },
                &CLOSES,
            );
            for (index, (actual, expected)) in actual.iter().zip(&expected).enumerate() {
                match actual {
                    Some(value) => assert_eq!(value.to_bits(), expected.to_bits()),
                    None => assert!(expected.is_nan(), "period {period} index {index}"),
                }
            }
        }
    }

    #[test]
    fn reset_restores_fresh_state() {
        let values = [1.0, 3.0, 2.0, 5.0, 4.0, 6.0, 2.5, 7.0, 3.0, 8.0];
        for spec in all_specs(3) {
            let mut indicator = spec.build();
            let first: Vec<_> = values.iter().map(|v| indicator.update(*v)).collect();
            indicator.reset();
            let second: Vec<_> = values.iter().map(|v| indicator.update(*v)).collect();
            assert_eq!(first, second, "{}", spec.id());
        }
    }

    #[test]
    fn first_valid_index_equals_warm_up() {
        let values = [1.0, 3.0, 2.0, 5.0, 4.0, 6.0, 2.5, 7.0, 3.0, 8.0];
        for spec in all_specs(3) {
            let first = run(&spec, &values)
                .iter()
                .position(Option::is_some)
                .map(|index| index + 1);
            assert_eq!(first, Some(spec.warm_up()), "{}", spec.id());
            assert_eq!(spec.build().warm_up(), spec.warm_up());
        }
    }

    #[test]
    fn period_zero_never_warms() {
        for spec in all_specs(0) {
            assert_eq!(spec.warm_up(), usize::MAX);
            assert!(run(&spec, &CLOSES).iter().all(Option::is_none));
        }
    }

    #[test]
    fn spec_json_round_trip() {
        let spec: IndicatorSpec =
            serde_json::from_str(r#"{"indicator":"rsi","period":14}"#).unwrap();
        assert_eq!(spec, IndicatorSpec::Rsi { period: 14 });
        assert_eq!(
            serde_json::to_string(&spec).unwrap(),
            r#"{"indicator":"rsi","period":14}"#
        );
        assert!(
            serde_json::from_str::<IndicatorSpec>(r#"{"indicator":"rsi","period":14,"x":1}"#)
                .is_err()
        );
        assert!(
            serde_json::from_str::<IndicatorSpec>(r#"{"indicator":"wma","period":3}"#).is_err()
        );
    }
}
