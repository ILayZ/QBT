use crate::backtest::{BacktestConfig, BacktestResult, BuyBudget};
use crate::data::Timeframe;
use crate::rng::SplitMix64;
use crate::strategy::Strategy;
use crate::strategy::catalog::{
    ORDER_AMOUNT, STRATEGIES, StrategyDefinition, builtin_strategy_for,
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

const MAX_TRIALS: usize = 10_000;
const MAX_CANDIDATES: usize = 1_000_000;
pub const MAX_WORKERS: usize = 256;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SearchSpec {
    pub version: u32,
    pub strategy: String,
    #[serde(default)]
    pub fixed: BTreeMap<String, Value>,
    #[serde(default)]
    pub config: BacktestConfig,
    #[serde(default)]
    pub budget: BuyBudget,
    pub space: Vec<ParameterDomain>,
    #[serde(default)]
    pub method: SearchMethod,
    pub objective: Objective,
    #[serde(default = "default_max_trials")]
    pub max_trials: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ParameterDomain {
    pub id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub values: Option<Vec<Value>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub range: Option<ValueRange>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ValueRange {
    pub start: f64,
    pub stop: f64,
    pub step: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchMethod {
    Grid {},
    Random { seed: u64, samples: usize },
}

impl Default for SearchMethod {
    fn default() -> Self {
        Self::Grid {}
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Objective {
    pub metric: SearchMetric,
    pub direction: SearchDirection,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchMetric {
    TotalReturn,
    Cagr,
    SharpeRatio,
    SortinoRatio,
    CalmarRatio,
    MaxDrawdown,
    UlcerIndex,
    WinRate,
    FinalValue,
}

impl SearchMetric {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::TotalReturn => "total_return",
            Self::Cagr => "cagr",
            Self::SharpeRatio => "sharpe_ratio",
            Self::SortinoRatio => "sortino_ratio",
            Self::CalmarRatio => "calmar_ratio",
            Self::MaxDrawdown => "max_drawdown",
            Self::UlcerIndex => "ulcer_index",
            Self::WinRate => "win_rate",
            Self::FinalValue => "final_value",
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchDirection {
    Maximize,
    Minimize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TrialMetrics {
    #[serde(deserialize_with = "nullable_metric")]
    pub total_return: f64,
    #[serde(deserialize_with = "nullable_metric")]
    pub cagr: f64,
    pub sharpe_ratio: Option<f64>,
    pub sortino_ratio: Option<f64>,
    pub calmar_ratio: Option<f64>,
    #[serde(deserialize_with = "nullable_metric")]
    pub max_drawdown: f64,
    #[serde(deserialize_with = "nullable_metric")]
    pub ulcer_index: f64,
    pub win_rate: Option<f64>,
    #[serde(deserialize_with = "nullable_metric")]
    pub final_value: f64,
    pub num_trades: usize,
    pub executed_orders: Option<usize>,
}

fn nullable_metric<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<f64, D::Error> {
    Ok(Option::<f64>::deserialize(deserializer)?.unwrap_or(f64::NAN))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Trial {
    pub id: usize,
    pub parameters: BTreeMap<String, Value>,
    pub strategy: Option<Strategy>,
    pub score: Option<f64>,
    pub metrics: Option<TrialMetrics>,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchOutcome {
    pub candidates: usize,
    pub trials: Vec<Trial>,
    pub ranking: Vec<usize>,
    pub best: Option<usize>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchOutput {
    pub version: u32,
    pub spec: SearchSpec,
    pub dataset: SearchDataset,
    pub executable_xxh3_128: String,
    #[serde(flatten)]
    pub outcome: SearchOutcome,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchDataset {
    pub bars_xxh3_128: String,
    pub rows: usize,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub quote_currency: Option<String>,
}

struct PreparedSearch {
    domains: Vec<Vec<Value>>,
    candidate_count: usize,
    strategy_name: String,
}

fn default_max_trials() -> usize {
    1_000
}

impl SearchSpec {
    /// Resolve and validate the space without simulating any strategy.
    pub fn shape(&self, platform_limit: Option<usize>) -> Result<(usize, usize)> {
        let candidates = self.prepare(platform_limit)?.candidate_count;
        let trials = match self.method {
            SearchMethod::Grid {} => candidates,
            SearchMethod::Random { samples, .. } => samples,
        };
        Ok((candidates, trials))
    }

    pub fn domain_values(&self) -> Result<Vec<Vec<Value>>> {
        self.space
            .iter()
            .map(|domain| {
                let integer = domain.range.is_some()
                    && self.strategy_definition()?.integer_parameter(&domain.id);
                domain_values(domain, integer)
            })
            .collect()
    }

    fn strategy_definition(&self) -> Result<&'static StrategyDefinition> {
        STRATEGIES
            .iter()
            .find(|definition| {
                definition.id.eq_ignore_ascii_case(&self.strategy)
                    || definition
                        .aliases
                        .iter()
                        .any(|alias| alias.eq_ignore_ascii_case(&self.strategy))
            })
            .with_context(|| format!("Unknown built-in strategy: {}", self.strategy))
    }

    fn prepare(&self, platform_limit: Option<usize>) -> Result<PreparedSearch> {
        ensure!(
            self.version == 1,
            "Unsupported search spec version {}",
            self.version
        );
        ensure!(
            (1..=MAX_TRIALS).contains(&self.max_trials),
            "max_trials must be between 1 and {MAX_TRIALS}"
        );
        ensure!(
            self.config.initial_capital.is_finite() && self.config.initial_capital > 0.0,
            "Initial capital must be positive"
        );
        ensure!(
            (0.0..1.0).contains(&self.config.trading_fee),
            "Trading fee must be in [0, 1)"
        );
        ensure!(
            (0.0..1.0).contains(&self.config.slippage),
            "Slippage must be in [0, 1)"
        );
        ensure!(
            self.config.risk_free_rate.is_finite(),
            "Risk-free rate must be finite"
        );
        for value in [
            self.budget.daily_limit,
            self.budget.min_notional,
            self.budget.entry_amount,
        ]
        .into_iter()
        .flatten()
        {
            ensure!(
                value.is_finite() && value > 0.0,
                "Budget must be finite and positive"
            );
        }
        let definition = self.strategy_definition()?;

        let fixed = self.fixed.clone();
        ensure!(
            !fixed.contains_key(ORDER_AMOUNT),
            "Set budget.entry_amount instead of order_amount"
        );
        validate_parameter_ids(definition, fixed.keys().map(String::as_str))?;
        build_strategy(
            &self.strategy,
            &fixed,
            self.budget.entry_amount,
            self.config.timeframe,
        )?;

        let mut seen = std::collections::HashSet::new();
        let mut domains = Vec::with_capacity(self.space.len());
        for domain in &self.space {
            ensure!(
                seen.insert(domain.id.as_str()),
                "Duplicate search parameter '{}'",
                domain.id
            );
            ensure!(
                !fixed.contains_key(&domain.id),
                "Parameter '{}' cannot be both fixed and in space",
                domain.id
            );
            ensure!(
                domain.id != ORDER_AMOUNT,
                "Set budget.entry_amount instead of order_amount"
            );
            validate_parameter_ids(definition, [domain.id.as_str()])?;
            let values = domain_values(domain, definition.integer_parameter(&domain.id))?;
            ensure!(
                (1..=10_000).contains(&values.len()),
                "Search domain '{}' must contain 1 to 10000 values",
                domain.id
            );
            for value in &values {
                let mut parameters = fixed.clone();
                parameters.insert(domain.id.clone(), value.clone());
                build_strategy(
                    &self.strategy,
                    &parameters,
                    self.budget.entry_amount,
                    self.config.timeframe,
                )?;
            }
            domains.push(values);
        }

        let candidate_count = domains
            .iter()
            .try_fold(1usize, |count, domain| count.checked_mul(domain.len()));
        let candidate_count = candidate_count.context("Search candidate count overflow")?;
        if let Some(limit) = platform_limit {
            let samples = match self.method {
                SearchMethod::Grid {} => candidate_count,
                SearchMethod::Random { samples, .. } => samples,
            };
            ensure!(
                self.max_trials <= limit && candidate_count <= limit && samples <= limit,
                "Search exceeds QBT_MAX_SEARCH_TRIALS={limit}"
            );
        }
        match self.method {
            SearchMethod::Grid {} => ensure!(
                candidate_count <= self.max_trials,
                "Search space has {candidate_count} candidates; max_trials is {}",
                self.max_trials
            ),
            SearchMethod::Random { samples, .. } => {
                ensure!(
                    candidate_count <= MAX_CANDIDATES,
                    "Random search supports at most {MAX_CANDIDATES} candidates"
                );
                ensure!(
                    (1..=self.max_trials.min(candidate_count)).contains(&samples),
                    "Random samples must be between 1 and {}",
                    self.max_trials.min(candidate_count)
                );
            }
        }
        Ok(PreparedSearch {
            domains,
            candidate_count,
            strategy_name: definition.id.to_owned(),
        })
    }
}

pub(crate) fn validate_parameter_ids<'a>(
    definition: &StrategyDefinition,
    ids: impl IntoIterator<Item = &'a str>,
) -> Result<()> {
    for id in ids {
        ensure!(
            definition.supports_parameter(id),
            "Strategy '{}' does not declare parameter '{id}'",
            definition.id
        );
    }
    Ok(())
}

pub(crate) fn build_strategy(
    name: &str,
    parameters: &BTreeMap<String, Value>,
    entry_amount: Option<f64>,
    timeframe: Timeframe,
) -> Result<Strategy> {
    let mut parameters: std::collections::HashMap<_, _> = parameters
        .iter()
        .map(|(id, value)| (id.clone(), value.clone()))
        .collect();
    if let Some(amount) = entry_amount {
        parameters.insert(ORDER_AMOUNT.to_owned(), Value::from(amount));
    }
    let strategy = builtin_strategy_for(name, &parameters, timeframe)?;
    strategy.validate_runtime_for(timeframe)?;
    Ok(strategy)
}

fn domain_values(domain: &ParameterDomain, integer_parameter: bool) -> Result<Vec<Value>> {
    match (&domain.values, &domain.range) {
        (Some(values), None) => Ok(values.clone()),
        (None, Some(range)) => {
            ensure!(
                range.start.is_finite() && range.stop.is_finite() && range.step.is_finite(),
                "Search range '{}' values must be finite",
                domain.id
            );
            ensure!(
                range.step > 0.0,
                "Search range '{}' step must be positive",
                domain.id
            );
            ensure!(
                range.stop >= range.start,
                "Search range '{}' stop must be at least start",
                domain.id
            );
            let raw_count = ((range.stop - range.start) / range.step + 1e-9).floor() + 1.0;
            ensure!(
                raw_count.is_finite() && (1.0..=10_000.0).contains(&raw_count),
                "Search domain '{}' must contain 1 to 10000 values",
                domain.id
            );
            let integer_endpoints =
                integer_parameter && range.start.fract() == 0.0 && range.stop.fract() == 0.0;
            (0..raw_count as usize)
                .map(|index| {
                    let value = range.start + index as f64 * range.step;
                    if integer_endpoints {
                        ensure!(
                            value >= 0.0 && value <= u64::MAX as f64 && value.fract() == 0.0,
                            "Search range '{}' has a value outside the integer domain",
                            domain.id
                        );
                        Ok(Value::from(value as u64))
                    } else {
                        serde_json::Number::from_f64(value)
                            .map(Value::Number)
                            .with_context(|| {
                                format!("Search range '{}' produced a non-finite value", domain.id)
                            })
                    }
                })
                .collect()
        }
        _ => anyhow::bail!(
            "Search domain '{}' must contain exactly one of values or range",
            domain.id
        ),
    }
}

fn candidate_indices(spec: &SearchSpec, candidate_count: usize) -> Vec<usize> {
    match spec.method {
        SearchMethod::Grid {} => (0..candidate_count).collect(),
        SearchMethod::Random { seed, samples } => {
            let mut indices: Vec<u64> = (0..candidate_count as u64).collect();
            let mut rng = SplitMix64::new(seed);
            for index in 0..samples {
                let selected = index + rng.next_below((candidate_count - index) as u64) as usize;
                indices.swap(index, selected);
            }
            indices.truncate(samples);
            indices.into_iter().map(|index| index as usize).collect()
        }
    }
}

fn decode_candidate(index: usize, domains: &[Vec<Value>]) -> Vec<Value> {
    let mut remaining = index;
    let mut values = vec![Value::Null; domains.len()];
    for position in (0..domains.len()).rev() {
        let radix = domains[position].len();
        values[position] = domains[position][remaining % radix].clone();
        remaining /= radix;
    }
    values
}

impl TrialMetrics {
    pub(crate) fn from_result(result: &BacktestResult) -> Self {
        Self {
            total_return: result.total_return,
            cagr: result.cagr,
            sharpe_ratio: result.sharpe_ratio,
            sortino_ratio: result.sortino_ratio,
            calmar_ratio: result.calmar_ratio,
            max_drawdown: result.max_drawdown,
            ulcer_index: result.ulcer_index,
            win_rate: result.win_rate,
            final_value: result.final_value,
            num_trades: result.num_trades,
            executed_orders: result.executed_orders,
        }
    }

    fn score(&self, metric: SearchMetric) -> Option<f64> {
        match metric {
            SearchMetric::TotalReturn => Some(self.total_return),
            SearchMetric::Cagr => Some(self.cagr),
            SearchMetric::SharpeRatio => self.sharpe_ratio,
            SearchMetric::SortinoRatio => self.sortino_ratio,
            SearchMetric::CalmarRatio => self.calmar_ratio,
            SearchMetric::MaxDrawdown => Some(self.max_drawdown),
            SearchMetric::UlcerIndex => Some(self.ulcer_index),
            SearchMetric::WinRate => self.win_rate,
            SearchMetric::FinalValue => Some(self.final_value),
        }
        .filter(|value| value.is_finite())
    }
}

pub fn run_trials(
    spec: &SearchSpec,
    workers: usize,
    run_one: impl Fn(&Strategy) -> Result<BacktestResult> + Sync,
) -> Result<SearchOutcome> {
    ensure!(
        (1..=MAX_WORKERS).contains(&workers),
        "workers must be between 1 and {MAX_WORKERS}"
    );
    let prepared = spec.prepare(None)?;
    let indices = candidate_indices(spec, prepared.candidate_count);
    let mut trials = indices
        .into_iter()
        .enumerate()
        .map(|(id, index)| {
            let values = decode_candidate(index, &prepared.domains);
            let mut parameters = spec.fixed.clone();
            for (domain, value) in spec.space.iter().zip(values) {
                parameters.insert(domain.id.clone(), value);
            }
            let strategy = build_strategy(
                &prepared.strategy_name,
                &parameters,
                spec.budget.entry_amount,
                spec.config.timeframe,
            )?;
            Ok(Trial {
                id,
                parameters,
                strategy: Some(strategy),
                score: None,
                metrics: None,
                error: None,
            })
        })
        .collect::<Result<Vec<_>>>()?;

    rayon::ThreadPoolBuilder::new()
        .num_threads(workers)
        .build()?
        .install(|| {
            trials.par_iter_mut().for_each(|trial| {
                if let Some(strategy) = &trial.strategy {
                    match run_one(strategy) {
                        Ok(result) => {
                            let metrics = TrialMetrics::from_result(&result);
                            trial.score = metrics.score(spec.objective.metric);
                            trial.metrics = Some(metrics);
                        }
                        Err(error) => trial.error = Some(format!("{error:#}")),
                    }
                }
            });
        });

    let mut ranking: Vec<usize> = (0..trials.len()).collect();
    ranking.sort_by(|left, right| {
        compare_trials(&trials[*left], &trials[*right], spec.objective.direction)
    });
    let best = ranking
        .iter()
        .copied()
        .find(|id| trials[*id].score.is_some());
    Ok(SearchOutcome {
        candidates: prepared.candidate_count,
        trials,
        ranking,
        best,
    })
}

fn compare_trials(left: &Trial, right: &Trial, direction: SearchDirection) -> std::cmp::Ordering {
    match (left.score, right.score) {
        (Some(left_score), Some(right_score)) => {
            let order = match direction {
                SearchDirection::Maximize => right_score.total_cmp(&left_score),
                SearchDirection::Minimize => left_score.total_cmp(&right_score),
            };
            order.then_with(|| left.id.cmp(&right.id))
        }
        (Some(_), None) => std::cmp::Ordering::Less,
        (None, Some(_)) => std::cmp::Ordering::Greater,
        (None, None) => left
            .error
            .is_some()
            .cmp(&right.error.is_some())
            .then_with(|| left.id.cmp(&right.id)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backtest::BacktestResult;

    fn spec(method: SearchMethod) -> SearchSpec {
        SearchSpec {
            version: 1,
            strategy: "MomentumSMA".to_owned(),
            fixed: BTreeMap::new(),
            config: BacktestConfig::default(),
            budget: BuyBudget::default(),
            space: vec![
                ParameterDomain {
                    id: "lookback".to_owned(),
                    values: Some(vec![Value::from(2), Value::from(3)]),
                    range: None,
                },
                ParameterDomain {
                    id: "buy_threshold".to_owned(),
                    values: Some(vec![Value::from(0), Value::from(1), Value::from(2)]),
                    range: None,
                },
            ],
            method,
            objective: Objective {
                metric: SearchMetric::SharpeRatio,
                direction: SearchDirection::Maximize,
            },
            max_trials: 1_000,
        }
    }

    fn result(final_value: f64, sharpe_ratio: Option<f64>) -> BacktestResult {
        BacktestResult {
            strategy_name: "MomentumSMA".to_owned(),
            initial_capital: 10_000.0,
            final_value,
            mean_asset_weight: None,
            dip_reserve: None,
            max_reserve_wait_hours: 0,
            skipped_buys: 0,
            below_minimum_buys: 0,
            total_return: final_value / 10_000.0 - 1.0,
            cagr: 0.0,
            sharpe_ratio,
            sortino_ratio: None,
            calmar_ratio: None,
            max_drawdown: 0.0,
            ulcer_index: 0.0,
            win_rate: None,
            profit_factor: None,
            num_trades: 0,
            executed_orders: Some(0),
            equity_curve: Vec::new(),
            trade_log: Vec::new(),
            cash_flow_metrics: None,
        }
    }

    #[test]
    fn grid_decoding_varies_last_domain_fastest() {
        let search = spec(SearchMethod::Grid {});
        let prepared = search.prepare(None).unwrap();
        let decoded: Vec<_> = (0..6)
            .map(|index| decode_candidate(index, &prepared.domains))
            .collect();
        assert_eq!(
            decoded,
            vec![
                vec![Value::from(2), Value::from(0)],
                vec![Value::from(2), Value::from(1)],
                vec![Value::from(2), Value::from(2)],
                vec![Value::from(3), Value::from(0)],
                vec![Value::from(3), Value::from(1)],
                vec![Value::from(3), Value::from(2)],
            ]
        );
    }

    #[test]
    fn seeded_random_indices_are_repeatable_and_distinct() {
        let search = spec(SearchMethod::Random {
            seed: 42,
            samples: 5,
        });
        let first = candidate_indices(&search, 6);
        assert_eq!(first, candidate_indices(&search, 6));
        let unique: std::collections::HashSet<_> = first.iter().collect();
        assert_eq!(unique.len(), first.len());
    }

    #[test]
    fn ranking_orders_scores_missing_values_and_errors() {
        let scores = [Some(1.0), None, Some(3.0), Some(3.0), None];
        let trials: Vec<_> = scores
            .into_iter()
            .enumerate()
            .map(|(id, score)| Trial {
                id,
                parameters: BTreeMap::new(),
                strategy: None,
                score,
                metrics: None,
                error: (id == 4).then(|| "failed".to_owned()),
            })
            .collect();
        let mut ranking: Vec<_> = (0..trials.len()).collect();
        ranking.sort_by(|left, right| {
            compare_trials(&trials[*left], &trials[*right], SearchDirection::Maximize)
        });
        assert_eq!(ranking, [2, 3, 0, 1, 4]);
        ranking.sort_by(|left, right| {
            compare_trials(&trials[*left], &trials[*right], SearchDirection::Minimize)
        });
        assert_eq!(ranking, [0, 2, 3, 1, 4]);
    }

    #[test]
    fn run_trials_records_injected_errors_and_stays_ordered() -> Result<()> {
        let search = spec(SearchMethod::Grid {});
        let outcome = run_trials(&search, 2, |strategy| {
            if matches!(strategy, Strategy::MomentumSMA { lookback: 3, .. }) {
                anyhow::bail!("injected error")
            }
            Ok(result(10_000.0, Some(1.0)))
        })?;
        assert_eq!(outcome.trials.len(), 6);
        assert!(
            outcome.trials[3]
                .error
                .as_deref()
                .unwrap()
                .contains("injected error")
        );
        assert_eq!(outcome.trials[3].score, None);
        Ok(())
    }

    #[test]
    fn integer_ranges_emit_integer_json_values() -> Result<()> {
        let domain = ParameterDomain {
            id: "lookback".to_owned(),
            values: None,
            range: Some(ValueRange {
                start: 2.0,
                stop: 6.0,
                step: 2.0,
            }),
        };
        assert_eq!(
            domain_values(&domain, true)?,
            [Value::from(2), Value::from(4), Value::from(6)]
        );
        Ok(())
    }

    #[test]
    fn invalid_budget_fails_before_invoking_trials() -> Result<()> {
        let mut search = spec(SearchMethod::Grid {});
        search.budget.daily_limit = Some(0.0);
        let invoked = std::sync::atomic::AtomicBool::new(false);
        assert!(
            run_trials(&search, 1, |_| {
                invoked.store(true, std::sync::atomic::Ordering::Relaxed);
                Ok(result(10_000.0, Some(1.0)))
            })
            .is_err()
        );
        assert!(!invoked.load(std::sync::atomic::Ordering::Relaxed));
        Ok(())
    }

    #[test]
    fn invalid_worker_count_is_rejected() {
        let search = spec(SearchMethod::Grid {});
        for workers in [0, MAX_WORKERS + 1] {
            let error = run_trials(&search, workers, |_| Ok(result(10_000.0, Some(1.0))))
                .unwrap_err()
                .to_string();
            assert!(error.contains("workers must be between 1 and"), "{error}");
        }
    }
}
