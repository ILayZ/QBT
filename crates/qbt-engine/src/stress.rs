use crate::{
    backtest::{BacktestConfig, BacktestResult, Backtester, BuyBudget},
    data::{Bar, PriceSeries},
    rng::SplitMix64,
    search::{MAX_WORKERS, SearchDataset, TrialMetrics, validate_parameter_ids},
    strategy::catalog::{ORDER_AMOUNT, STRATEGIES, builtin_strategy_for},
};
use anyhow::{Context, Result, ensure};
use rayon::prelude::*;
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashSet};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StressSpec {
    pub version: u32,
    pub strategy: String,
    #[serde(default)]
    pub fixed: BTreeMap<String, Value>,
    #[serde(default, deserialize_with = "configuration")]
    pub config: BacktestConfig,
    #[serde(default, deserialize_with = "budget")]
    pub budget: BuyBudget,
    pub scenarios: Vec<Scenario>,
}

fn with_defaults<'de, D, T>(d: D, optional: &[&str]) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: Default + Serialize + serde::de::DeserializeOwned,
{
    let patch = Map::<String, Value>::deserialize(d)?;
    let mut defaults = serde_json::to_value(T::default()).map_err(serde::de::Error::custom)?;
    let map = defaults
        .as_object_mut()
        .expect("configuration defaults are an object");
    for (key, value) in patch {
        if !map.contains_key(&key) && !optional.contains(&key.as_str()) {
            return Err(serde::de::Error::custom(format!("Unknown field: {key}")));
        }
        map.insert(key, value);
    }
    serde_json::from_value(defaults).map_err(serde::de::Error::custom)
}

fn configuration<'de, D: Deserializer<'de>>(d: D) -> Result<BacktestConfig, D::Error> {
    with_defaults(d, &["timeframe", "execution", "cash_flows"])
}

fn budget<'de, D: Deserializer<'de>>(d: D) -> Result<BuyBudget, D::Error> {
    with_defaults(d, &[])
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scenario {
    pub id: String,
    #[serde(default = "one")]
    pub fee_multiplier: f64,
    #[serde(default)]
    pub slippage_add: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bootstrap: Option<Bootstrap>,
}

fn one() -> f64 {
    1.0
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bootstrap {
    pub block_bars: usize,
    pub samples: usize,
    pub seed: u64,
}

#[derive(Debug, Serialize)]
pub struct StressOutput {
    pub version: u32,
    pub spec: StressSpec,
    pub dataset: SearchDataset,
    pub executable_xxh3_128: String,
    #[serde(flatten)]
    pub outcome: StressOutcome,
    pub quantile_convention: &'static str,
}

#[derive(Debug, Serialize)]
pub struct StressOutcome {
    pub baseline: TrialMetrics,
    pub scenarios: Vec<ScenarioOutcome>,
}

#[derive(Debug, Serialize)]
pub struct ScenarioOutcome {
    pub id: String,
    pub definition: Scenario,
    #[serde(flatten)]
    pub outcome: ScenarioResult,
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum ScenarioResult {
    Cost {
        result: TrialMetrics,
    },
    Bootstrap {
        samples: Vec<Sample>,
        summary: Box<BootstrapSummary>,
    },
}

#[derive(Debug, Serialize)]
pub struct Sample {
    pub sample: usize,
    pub metrics: Option<TrialMetrics>,
    pub error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct BootstrapSummary {
    pub total_return: Distribution,
    pub max_drawdown: Distribution,
    pub sharpe_ratio: Distribution,
}

#[derive(Debug, Serialize)]
pub struct Distribution {
    pub count_defined: usize,
    pub count_undefined: usize,
    pub mean: Option<f64>,
    pub p05: Option<f64>,
    pub p25: Option<f64>,
    pub p50: Option<f64>,
    pub p75: Option<f64>,
    pub p95: Option<f64>,
}

fn distribution(values: impl IntoIterator<Item = Option<f64>>) -> Distribution {
    let mut finite = Vec::new();
    let mut count_undefined = 0;
    for value in values {
        match value.filter(|x| x.is_finite()) {
            Some(x) => finite.push(x),
            None => count_undefined += 1,
        }
    }
    finite.sort_by(f64::total_cmp);
    let count_defined = finite.len();
    let rank = |p: usize| {
        (p * count_defined)
            .div_ceil(100)
            .checked_sub(1)
            .map(|i| finite[i])
    };
    Distribution {
        count_defined,
        count_undefined,
        mean: (count_defined > 0).then(|| finite.iter().map(|x| x / count_defined as f64).sum()),
        p05: rank(5),
        p25: rank(25),
        p50: rank(50),
        p75: rank(75),
        p95: rank(95),
    }
}

fn shocked(baseline: &BacktestConfig, scenario: &Scenario) -> Result<BacktestConfig> {
    ensure!(
        scenario.fee_multiplier.is_finite() && scenario.fee_multiplier >= 0.0,
        "Scenario {}: fee_multiplier must be finite and nonnegative",
        scenario.id
    );
    let mut config = baseline.clone();
    if scenario.fee_multiplier != 1.0 {
        config.trading_fee *= scenario.fee_multiplier;
    }
    if scenario.slippage_add != 0.0 {
        config.slippage += scenario.slippage_add;
    }
    ensure!(
        (0.0..1.0).contains(&config.trading_fee),
        "Scenario {}: shocked fee must be in [0, 1)",
        scenario.id
    );
    ensure!(
        (0.0..1.0).contains(&config.slippage),
        "Scenario {}: shocked slippage must be in [0, 1)",
        scenario.id
    );
    Ok(config)
}

fn bootstrap_path(source: &PriceSeries, definition: Bootstrap, sample: usize) -> PriceSeries {
    let n = source.len();
    let mut bars = Vec::with_capacity(n);
    bars.push(source.bars[0].clone());
    let mut last = bars[0].close;
    let mut rng =
        SplitMix64::new(definition.seed ^ (sample as u64).wrapping_mul(0x9E3779B97F4A7C15));
    while bars.len() < n {
        let start = 1 + rng.next_below((n - definition.block_bars) as u64) as usize;
        let count = definition.block_bars.min(n - bars.len());
        for i in start..start + count {
            let src = &source.bars[i];
            let prev = source.bars[i - 1].close;
            let scale = |price| last * price / prev;
            let bar = Bar {
                timestamp: source.bars[bars.len()].timestamp,
                open: scale(src.open),
                high: scale(src.high),
                low: scale(src.low),
                close: scale(src.close),
                volume: src.volume,
            };
            last = bar.close;
            bars.push(bar);
        }
    }
    PriceSeries {
        symbol: source.symbol.clone(),
        bars,
    }
}

pub fn run_stress(
    spec: &StressSpec,
    series: &PriceSeries,
    workers: usize,
) -> Result<StressOutcome> {
    ensure!(
        spec.version == 1,
        "Unsupported stress spec version {}",
        spec.version
    );
    ensure!(series.len() >= 3, "Stress requires at least 3 bars");
    ensure!(
        (1..=MAX_WORKERS).contains(&workers),
        "workers must be between 1 and {MAX_WORKERS}"
    );
    series.validate_with(spec.config.timeframe)?;
    ensure!(
        spec.config.initial_capital.is_finite() && spec.config.initial_capital > 0.0,
        "Initial capital must be finite and positive"
    );
    ensure!(
        spec.config.risk_free_rate.is_finite(),
        "Risk-free rate must be finite"
    );
    ensure!(
        (0.0..1.0).contains(&spec.config.trading_fee),
        "Trading fee must be in [0, 1)"
    );
    ensure!(
        (0.0..1.0).contains(&spec.config.slippage),
        "Slippage must be in [0, 1)"
    );
    spec.budget.validate()?;
    let definition = STRATEGIES
        .iter()
        .find(|def| {
            def.id.eq_ignore_ascii_case(&spec.strategy)
                || def
                    .aliases
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(&spec.strategy))
        })
        .with_context(|| format!("Unknown built-in strategy: {}", spec.strategy))?;
    ensure!(
        !spec.fixed.contains_key(ORDER_AMOUNT),
        "Set budget.entry_amount instead of order_amount"
    );
    validate_parameter_ids(definition, spec.fixed.keys().map(String::as_str))?;
    let timeframe = spec.config.timeframe;
    let mut parameters: std::collections::HashMap<_, _> = spec.fixed.clone().into_iter().collect();
    if let Some(amount) = spec.budget.entry_amount {
        parameters.insert(ORDER_AMOUNT.to_owned(), Value::from(amount));
    }
    let strategy = builtin_strategy_for(definition.id, &parameters, timeframe)?;
    strategy.validate_runtime_for(timeframe)?;
    let mut ids = HashSet::new();
    let mut configs = Vec::new();
    for scenario in &spec.scenarios {
        ensure!(
            (1..=32).contains(&scenario.id.len())
                && scenario
                    .id
                    .bytes()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_'),
            "Invalid scenario id {:?}",
            scenario.id
        );
        ensure!(
            ids.insert(&scenario.id),
            "Duplicate scenario id {}",
            scenario.id
        );
        configs.push(shocked(&spec.config, scenario)?);
        if let Some(b) = scenario.bootstrap {
            ensure!(
                (1..series.len()).contains(&b.block_bars),
                "Scenario {}: block_bars must be between 1 and {}",
                scenario.id,
                series.len() - 1
            );
            ensure!(
                (1..=10_000).contains(&b.samples),
                "Scenario {}: samples must be between 1 and 10000",
                scenario.id
            );
        }
    }
    let run = |config: BacktestConfig, prices: &PriceSeries| -> Result<BacktestResult> {
        Backtester::new(config).run_with_budget(prices, &strategy, &spec.budget, |_| Ok(()))
    };
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(workers)
        .build()?;
    let baseline = TrialMetrics::from_result(
        &run(spec.config.clone(), series).context("Stress baseline failed")?,
    );
    let mut scenarios = Vec::with_capacity(spec.scenarios.len());
    for (scenario, config) in spec.scenarios.iter().zip(configs) {
        let outcome = if let Some(bootstrap) = scenario.bootstrap {
            let samples: Vec<_> = pool.install(|| {
                (0..bootstrap.samples)
                    .into_par_iter()
                    .map(|sample| {
                        let prices = bootstrap_path(series, bootstrap, sample);
                        match run(config.clone(), &prices) {
                            Ok(result) => Sample {
                                sample,
                                metrics: Some(TrialMetrics::from_result(&result)),
                                error: None,
                            },
                            Err(error) => Sample {
                                sample,
                                metrics: None,
                                error: Some(format!("{error:#}")),
                            },
                        }
                    })
                    .collect()
            });
            let summary = BootstrapSummary {
                total_return: distribution(
                    samples
                        .iter()
                        .map(|s| s.metrics.as_ref().map(|m| m.total_return)),
                ),
                max_drawdown: distribution(
                    samples
                        .iter()
                        .map(|s| s.metrics.as_ref().map(|m| m.max_drawdown)),
                ),
                sharpe_ratio: distribution(
                    samples
                        .iter()
                        .map(|s| s.metrics.as_ref().and_then(|m| m.sharpe_ratio)),
                ),
            };
            ScenarioResult::Bootstrap {
                samples,
                summary: Box::new(summary),
            }
        } else {
            let result = run(config, series)
                .with_context(|| format!("Stress scenario {} failed", scenario.id))?;
            ScenarioResult::Cost {
                result: TrialMetrics::from_result(&result),
            }
        };
        scenarios.push(ScenarioOutcome {
            id: scenario.id.clone(),
            definition: scenario.clone(),
            outcome,
        });
    }
    Ok(StressOutcome {
        baseline,
        scenarios,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Duration, TimeZone, Utc};

    fn fixture() -> PriceSeries {
        let start = Utc.timestamp_opt(0, 0).unwrap();
        let closes = [100.0_f64, 80., 120., 60., 90., 45.];
        let bars = closes
            .iter()
            .enumerate()
            .map(|(i, &close)| {
                let open = closes[i.saturating_sub(1)];
                Bar {
                    timestamp: start + Duration::hours(i as i64),
                    open,
                    close,
                    high: open.max(close) + 2.0,
                    low: open.min(close) - 2.0,
                    volume: 100.0 + i as f64,
                }
            })
            .collect();
        PriceSeries {
            symbol: "FIXTURE".to_owned(),
            bars,
        }
    }

    #[test]
    fn neutral_cost_shock_preserves_complete_result() -> Result<()> {
        let prices = fixture();
        let baseline = BacktestConfig {
            slippage: -0.0,
            ..BacktestConfig::default()
        };
        let scenario = Scenario {
            id: "neutral".into(),
            fee_multiplier: 1.,
            slippage_add: 0.,
            bootstrap: None,
        };
        let config = shocked(&baseline, &scenario)?;
        assert_eq!(config.slippage.to_bits(), baseline.slippage.to_bits());
        let strategy = builtin_strategy_for("DCA", &Default::default(), baseline.timeframe)?;
        assert_eq!(
            serde_json::to_vec(&Backtester::new(baseline).run(&prices, &strategy)?)?,
            serde_json::to_vec(&Backtester::new(config).run(&prices, &strategy)?)?
        );
        Ok(())
    }

    #[test]
    fn full_size_block_preserves_ratios_and_ohlc() -> Result<()> {
        let source = fixture();
        for seed in [0, 42, u64::MAX] {
            let synthetic = bootstrap_path(
                &source,
                Bootstrap {
                    block_bars: source.len() - 1,
                    samples: 1,
                    seed,
                },
                0,
            );
            synthetic.validate()?;
            assert_eq!(
                serde_json::to_vec(&synthetic.bars[0])?,
                serde_json::to_vec(&source.bars[0])?
            );
            for (i, (a, b)) in synthetic.bars.iter().zip(&source.bars).enumerate().skip(1) {
                assert_eq!(a.timestamp, b.timestamp);
                assert_eq!(a.volume, b.volume);
                let actual = synthetic.bars[i - 1].close;
                let expected = source.bars[i - 1].close;
                for (x, y) in [
                    (a.open, b.open),
                    (a.high, b.high),
                    (a.low, b.low),
                    (a.close, b.close),
                ] {
                    assert!((x / actual - y / expected).abs() < 1e-14);
                }
            }
        }
        Ok(())
    }

    #[test]
    fn nearest_rank_and_undefined() {
        let d = distribution([
            Some(5.),
            Some(1.),
            Some(4.),
            Some(2.),
            Some(3.),
            None,
            Some(f64::NAN),
        ]);
        assert_eq!(
            [d.p05, d.p25, d.p50, d.p75, d.p95],
            [Some(1.), Some(2.), Some(3.), Some(4.), Some(5.)]
        );
        assert_eq!(
            (d.count_defined, d.count_undefined, d.mean),
            (5, 2, Some(3.))
        );
        let d = distribution([None]);
        assert_eq!([d.mean, d.p05, d.p25, d.p50, d.p75, d.p95], [None; 6]);
        assert_eq!((d.count_defined, d.count_undefined), (0, 1));
    }

    #[test]
    fn bootstrap_drawdowns_match_hand_calculation() -> Result<()> {
        let spec: StressSpec = serde_json::from_str(
            r#"{
            "version":1,"strategy":"DCA","fixed":{"dca_interval":24},
            "config":{"initial_capital":1000,"trading_fee":0,"slippage":0},
            "budget":{"entry_amount":1000},
            "scenarios":[{"id":"resample","bootstrap":{"block_bars":2,"samples":3,"seed":42}}]
        }"#,
        )?;
        let prices = fixture();
        let b = spec.scenarios[0].bootstrap.unwrap();
        // Seed 42 starts the blocks at [2,4,3], [4,3,1], and [4,1,4].
        let expected = [
            [100., 150., 75., 112.5, 56.25, 28.125],
            [100., 150., 75., 37.5, 56.25, 45.],
            [100., 150., 75., 60., 90., 135.],
        ];
        for (i, closes) in expected.iter().enumerate() {
            let path = bootstrap_path(&prices, b, i);
            path.validate()?;
            assert_eq!(
                path.bars.iter().map(|bar| bar.close).collect::<Vec<_>>(),
                closes
            );
        }
        let outcome = run_stress(&spec, &prices, 4)?;
        let ScenarioResult::Bootstrap { samples, summary } = &outcome.scenarios[0].outcome else {
            panic!("expected bootstrap")
        };
        // One 100%-equity buy at 100; max peak 150, troughs 28.125, 37.5, 60.
        for (sample, expected) in samples.iter().zip([0.8125, 0.75, 0.6]) {
            assert!((sample.metrics.as_ref().unwrap().max_drawdown - expected).abs() < 1e-12);
        }
        let d = &summary.max_drawdown;
        for (actual, expected) in [d.p05, d.p25, d.p50, d.p75, d.p95]
            .into_iter()
            .zip([0.6, 0.6, 0.75, 0.8125, 0.8125])
        {
            assert!((actual.unwrap() - expected).abs() < 1e-12);
        }
        Ok(())
    }
}
