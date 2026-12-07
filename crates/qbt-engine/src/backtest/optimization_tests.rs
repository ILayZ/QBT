use super::*;
use crate::search::SearchSpec;
use chrono::{Duration, TimeZone, Utc};
use serde_json::{Value, json};

fn series_from_prices(prices: impl IntoIterator<Item = f64>) -> PriceSeries {
    let start = Utc.with_ymd_and_hms(2025, 1, 1, 0, 0, 0).unwrap();
    PriceSeries {
        symbol: "SYNTHETIC".to_owned(),
        bars: prices
            .into_iter()
            .enumerate()
            .map(|(i, price)| Bar {
                timestamp: start + Duration::hours(i as i64),
                open: price,
                close: price,
                low: price,
                high: price,
                volume: 100.0,
            })
            .collect(),
    }
}

fn one_month_windows() -> WalkForwardConfig {
    WalkForwardConfig {
        train_months: 1,
        test_months: 1,
        step_months: 1,
    }
}

fn search(strategy: &str, space: Value) -> Result<SearchSpec> {
    Ok(serde_json::from_value(json!({
        "version": 1,
        "strategy": strategy,
        "space": space,
        "objective": { "metric": "total_return", "direction": "maximize" },
        "config": BacktestConfig {
            initial_capital: 1000.0,
            trading_fee: 0.0,
            slippage: 0.0,
            risk_free_rate: 0.0,
            ..Default::default()
        }
    }))?)
}

#[test]
fn optimization_is_invariant_to_test_prices_and_keeps_train_scores() -> Result<()> {
    let mut prices = vec![100.0; 2880];
    for (i, price) in prices[720..1440].iter_mut().enumerate() {
        *price += i as f64 * 0.0008;
    }
    let spec = search("MomentumSMA", json!([{"id":"lookback","values":[10,20]}]))?;
    let before = Backtester::walk_forward_optimized(
        &series_from_prices(prices.clone()),
        &one_month_windows(),
        &spec,
        |_| {},
    )?;
    for price in &mut prices[720..1440] {
        *price *= 1.5;
    }
    let after = Backtester::walk_forward_optimized(
        &series_from_prices(prices),
        &one_month_windows(),
        &spec,
        |_| {},
    )?;
    assert_eq!(before.optimization.len(), 3);
    assert_eq!(
        serde_json::to_value(&before.optimization[0].selected)?,
        serde_json::to_value(&after.optimization[0].selected)?
    );
    assert_eq!(
        serde_json::to_value(&before.optimization[0].candidates)?,
        serde_json::to_value(&after.optimization[0].candidates)?
    );
    assert_ne!(
        before.result.out_of_sample_results[0].total_return,
        after.result.out_of_sample_results[0].total_return
    );
    Ok(())
}

#[test]
fn ties_select_trial_zero_and_undefined_objectives_fail_the_fold() -> Result<()> {
    let series = series_from_prices(vec![100.0; 2880]);
    let mut spec = search("MomentumSMA", json!([{"id":"lookback","values":[10,20]}]))?;
    let optimized =
        Backtester::walk_forward_optimized(&series, &one_month_windows(), &spec, |_| {})?;
    for fold in optimized.optimization {
        assert_eq!(fold.selected.trial, 0);
        assert!(fold.candidates.iter().all(|trial| trial.score == Some(0.0)));
    }
    spec.objective.metric = crate::search::SearchMetric::SharpeRatio;
    let error = Backtester::walk_forward_optimized(&series, &one_month_windows(), &spec, |_| {})
        .unwrap_err();
    assert_eq!(
        error.to_string(),
        "Fold 1: no candidate has a defined sharpe_ratio"
    );
    Ok(())
}

#[test]
fn selected_strategy_warms_up_and_insufficient_data_is_reported() -> Result<()> {
    let mut prices = vec![100.0; 1440];
    prices[720] = 103.0;
    let mut series = series_from_prices(prices);
    let mut spec = search("MomentumSMA", json!([{"id":"lookback","values":[10,700]}]))?;
    spec.config.trading_fee = 0.001;
    let optimized =
        Backtester::walk_forward_optimized(&series, &one_month_windows(), &spec, |_| {})?;
    assert!(
        optimized.optimization[0]
            .candidates
            .iter()
            .all(|trial| trial.score.is_some())
    );
    let result = &optimized.result.out_of_sample_results[0];
    assert_eq!(result.executed_orders, Some(1));
    assert!(result.equity_curve[1] < result.equity_curve[0]);
    series.bars.pop();
    let error = Backtester::walk_forward_optimized(&series, &one_month_windows(), &spec, |_| {})
        .unwrap_err();
    assert!(error.to_string().contains("Insufficient data"));
    Ok(())
}

#[test]
fn each_fold_gets_a_fresh_daily_budget() -> Result<()> {
    let mut prices = vec![100.0; 2880];
    for (i, price) in prices.iter_mut().enumerate() {
        if i >= 720 {
            *price += (i % 24) as f64;
        }
    }
    let series = series_from_prices(prices);
    let mut spec = search("DCA", json!([{"id":"dca_interval","values":[1]}]))?;
    spec.budget.daily_limit = Some(10.0);
    spec.budget.entry_amount = Some(10.0);
    let optimized =
        Backtester::walk_forward_optimized(&series, &one_month_windows(), &spec, |_| {})?;
    for result in &optimized.result.out_of_sample_results {
        assert_eq!(result.initial_capital, 1000.0);
        assert_eq!(result.executed_orders, Some(30));
        assert_eq!(result.equity_curve[2], 990.0 + 10.0 / 101.0 * 102.0);
    }
    Ok(())
}

#[test]
fn walk_forward_keeps_the_backtest_trace_target() -> Result<()> {
    use std::{process::Command, sync::Mutex};
    use tracing::{Event, Metadata, Subscriber, span};

    // Tracing callsite interest is cached across threads. Isolate this assertion
    // from other walk-forward tests concurrently exercising the same callsites.
    const CHILD: &str = "QBT_TEST_WALK_FORWARD_TRACE_CHILD";
    if std::env::var_os(CHILD).is_none() {
        let output = Command::new(std::env::current_exe()?)
            .env(CHILD, "1")
            .args([
                "--exact",
                "backtest::optimization_tests::walk_forward_keeps_the_backtest_trace_target",
            ])
            .output()?;
        ensure!(
            output.status.success(),
            "Tracing assertion failed: {}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        return Ok(());
    }

    static TARGETS: Mutex<Vec<&'static str>> = Mutex::new(Vec::new());
    struct Capture;

    impl Subscriber for Capture {
        fn enabled(&self, _: &Metadata<'_>) -> bool {
            true
        }

        fn new_span(&self, _: &span::Attributes<'_>) -> span::Id {
            span::Id::from_u64(1)
        }

        fn record(&self, _: &span::Id, _: &span::Record<'_>) {}
        fn record_follows_from(&self, _: &span::Id, _: &span::Id) {}

        fn event(&self, event: &Event<'_>) {
            let metadata = event.metadata();
            let fields = metadata.fields();
            if fields.field("train_months").is_some() || fields.field("oos_periods").is_some() {
                TARGETS.lock().unwrap().push(metadata.target());
            }
        }

        fn enter(&self, _: &span::Id) {}
        fn exit(&self, _: &span::Id) {}
    }

    tracing::subscriber::set_global_default(Capture)?;
    Backtester::default().walk_forward(
        &series_from_prices(vec![100.0; 1440]),
        |_, _| Strategy::DCA {
            interval_hours: 24,
            amount: 100.0,
        },
        &one_month_windows(),
    )?;
    assert_eq!(
        *TARGETS.lock().unwrap(),
        ["qbt_engine::backtest", "qbt_engine::backtest"]
    );
    Ok(())
}
