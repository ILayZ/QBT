use super::*;
use crate::data::{Bar, Timeframe};
use crate::metrics::ProfitFactor;
use chrono::{TimeZone, Utc};

fn make_series(prices: Vec<f64>) -> PriceSeries {
    make_series_with(prices, Timeframe::H1)
}

fn make_series_with(prices: Vec<f64>, timeframe: Timeframe) -> PriceSeries {
    let bars: Vec<Bar> = prices
        .iter()
        .enumerate()
        .map(|(i, p)| Bar {
            timestamp: Utc
                .timestamp_opt(i as i64 * timeframe.seconds(), 0)
                .unwrap(),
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
fn serializes_only_non_hourly_timeframes() -> Result<()> {
    let mut json = serde_json::to_value(BacktestConfig::default())?;
    assert!(json.get("timeframe").is_none());
    let legacy: BacktestConfig = serde_json::from_value(json.clone())?;
    assert_eq!(legacy.timeframe, Timeframe::H1);

    json["timeframe"] = serde_json::json!("1h");
    let hourly: BacktestConfig = serde_json::from_value(json)?;
    assert!(serde_json::to_value(hourly)?.get("timeframe").is_none());

    let quarter_hourly = BacktestConfig {
        timeframe: Timeframe::M15,
        ..legacy
    };
    let json = serde_json::to_value(quarter_hourly)?;
    assert_eq!(json["timeframe"], "15m");
    assert_eq!(
        serde_json::from_value::<BacktestConfig>(json)?.timeframe,
        Timeframe::M15
    );
    Ok(())
}

#[test]
fn annualizes_daily_returns_using_365_bars() -> Result<()> {
    let series = make_series_with((100..190).map(f64::from).collect(), Timeframe::D1);
    let strategy = Strategy::DCA {
        interval_hours: 24,
        amount: 10.0,
    };
    let bt = Backtester::new(BacktestConfig {
        timeframe: Timeframe::D1,
        ..Default::default()
    });
    let result = bt.run(&series, &strategy)?;
    let equity = result.equity_curve;
    let expected =
        (equity.last().unwrap() / equity[0]).powf(365.0 / (equity.len() - 1) as f64) - 1.0;
    assert!(expected > 0.0);
    assert!((result.cagr - expected).abs() < 1e-12);
    Ok(())
}

#[test]
fn converts_dca_hours_on_four_hour_bars() -> Result<()> {
    let series = make_series_with(vec![100.0; 30], Timeframe::H4);
    let bt = Backtester::new(BacktestConfig {
        timeframe: Timeframe::H4,
        ..Default::default()
    });
    let daily = Strategy::DCA {
        interval_hours: 24,
        amount: 10.0,
    };
    assert_eq!(bt.run(&series, &daily)?.executed_orders, Some(5));

    let hourly = Strategy::DCA {
        interval_hours: 1,
        amount: 10.0,
    };
    let error = bt.run(&series, &hourly).unwrap_err();
    assert_eq!(
        error.to_string(),
        "DCA interval of 1 h is not a whole number of 4h bars"
    );
    Ok(())
}

#[test]
fn dip_lookback_uses_bars_and_reserve_wait_uses_hours() -> Result<()> {
    let series = make_series_with(vec![100.0; 10], Timeframe::M15);
    let strategy = Strategy::DipDCA {
        daily_allocation: 10.0,
        lookback_hours: 1,
        drop_fraction: 0.05,
    };
    let bt = Backtester::new(BacktestConfig {
        timeframe: Timeframe::M15,
        ..Default::default()
    });
    let result = bt.run(&series, &strategy)?;
    assert_eq!(result.executed_orders, Some(0));
    assert_eq!(result.max_reserve_wait_hours, 2);

    let series = make_series_with(vec![100.0, 100.0, 100.0, 90.0, 90.0], Timeframe::M15);
    let result = bt.run(&series, &strategy)?;
    assert_eq!(result.executed_orders, Some(1));
    Ok(())
}

#[test]
fn daily_budget_uses_utc_execution_dates_on_quarter_hour_bars() -> Result<()> {
    let mut series = make_series_with(vec![100.0; 189], Timeframe::M15);
    for bar in &mut series.bars {
        bar.timestamp += chrono::Duration::minutes(45);
    }
    let strategy = Strategy::DCA {
        interval_hours: 1,
        amount: 10.0,
    };
    let bt = Backtester::new(BacktestConfig {
        timeframe: Timeframe::M15,
        trading_fee: 0.0,
        slippage: 0.0,
        ..Default::default()
    });
    let budget = BuyBudget {
        daily_limit: Some(15.0),
        ..Default::default()
    };
    let mut fills = Vec::new();
    bt.run_with_budget(&series, &strategy, &budget, |event| {
        if event.side == "buy" && event.status == "filled" {
            fills.push((event.execution_time, event.quantity * event.price));
        }
        Ok(())
    })?;
    assert_eq!(
        fills,
        [(1, 10.0), (2, 5.0), (24, 10.0), (25, 5.0)]
            .map(|(hour, amount)| (Utc.timestamp_opt(hour * 3_600, 0).unwrap(), amount))
    );
    Ok(())
}

#[test]
fn walk_forward_uses_30_daily_bars_per_month() -> Result<()> {
    let mut series = make_series_with(vec![100.0; 90], Timeframe::D1);
    let bt = Backtester::new(BacktestConfig {
        timeframe: Timeframe::D1,
        ..Default::default()
    });
    let strategy = |_, _| Strategy::DCA {
        interval_hours: 24,
        amount: 10.0,
    };
    let config = WalkForwardConfig {
        train_months: 1,
        test_months: 1,
        step_months: 1,
    };
    let result = bt.walk_forward(&series, strategy, &config)?;
    assert_eq!(result.out_of_sample_results.len(), 2);
    assert_eq!(result.bounds[0].test_start, series.bars[30].timestamp);

    series.bars.truncate(59);
    let error = bt.walk_forward(&series, strategy, &config).unwrap_err();
    assert!(error.to_string().contains("Insufficient data"));
    Ok(())
}

#[test]
fn execution_policy_is_optional_in_backtest_config() -> Result<()> {
    let mut json = serde_json::to_value(BacktestConfig::default())?;
    assert!(json.get("execution").is_none());

    let legacy: BacktestConfig = serde_json::from_value(json.clone())?;
    assert_eq!(legacy.execution, ExecutionPolicy::NextOpen);

    json["execution"] = serde_json::json!({"model": "next_open"});
    let explicit: BacktestConfig = serde_json::from_value(json.clone())?;
    assert_eq!(explicit.execution, ExecutionPolicy::NextOpen);

    json["execution"] = serde_json::json!({"model": "teleport"});
    assert!(serde_json::from_value::<BacktestConfig>(json).is_err());
    Ok(())
}

#[test]
fn walk_forward_warms_momentum_from_train_bars() -> Result<()> {
    let mut prices = vec![100.0; 1440];
    prices[720] = 102.0;
    let series = make_series(prices);
    let strategy = Strategy::MomentumSMA {
        lookback: 3,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.0,
        slippage: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let result = bt.walk_forward(
        &series,
        |_, _| strategy.clone(),
        &WalkForwardConfig {
            train_months: 1,
            test_months: 1,
            step_months: 1,
        },
    )?;

    let [window] = result.out_of_sample_results.as_slice() else {
        panic!("expected one test window");
    };
    assert_eq!(window.executed_orders, Some(1));
    assert_eq!(window.initial_capital, 1000.0);
    assert_eq!(window.equity_curve.len(), 720);
    Ok(())
}

#[test]
fn walk_forward_ignores_train_signals_and_starts_each_window_fresh() -> Result<()> {
    let mut prices = vec![100.0; 2160];
    prices[719] = 120.0;
    prices[1439] = 120.0;
    let series = make_series(prices);
    let strategy = Strategy::MomentumSMA {
        lookback: 3,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.0,
        slippage: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let result = bt.walk_forward(
        &series,
        |_, _| strategy.clone(),
        &WalkForwardConfig {
            train_months: 1,
            test_months: 1,
            step_months: 1,
        },
    )?;

    assert_eq!(result.out_of_sample_results.len(), 2);
    for window in result.out_of_sample_results {
        assert_eq!(window.executed_orders, Some(0));
        assert_eq!(window.initial_capital, 1000.0);
        assert_eq!(window.equity_curve.first(), Some(&1000.0));
        assert_eq!(window.equity_curve.len(), 720);
    }
    Ok(())
}

#[test]
fn metrics_distinguish_undefined_ratios_and_realized_results() -> Result<()> {
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.0,
        slippage: 0.0,
        risk_free_rate: 0.03,
        ..Default::default()
    });
    let cash = Strategy::Custom {
        name: "Cash".into(),
        config: serde_json::Value::Null,
    };
    let dca = Strategy::DCA {
        interval_hours: 24,
        amount: 100.0,
    };
    let momentum = Strategy::MomentumSMA {
        lookback: 2,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let run = |prices, strategy| {
        let mut orders = Vec::new();
        let result = bt.run_with_budget(
            &make_series(prices),
            strategy,
            &BuyBudget::default(),
            |order| {
                orders.push(order);
                Ok(())
            },
        )?;
        Ok::<_, anyhow::Error>((result, orders))
    };

    let (idle, idle_orders) = run(vec![100.0, 110.0, 120.0, 130.0], &cash)?;
    assert!(idle_orders.is_empty());
    assert_eq!(idle.initial_capital, 1000.0);
    assert_eq!(idle.equity_curve, vec![1000.0; 4]);
    assert_eq!(idle.final_value, 1000.0);
    assert_eq!(idle.total_return, 0.0);
    assert_eq!(idle.max_drawdown, 0.0);
    assert_eq!(idle.num_trades, 0);
    assert_eq!(idle.sharpe_ratio, None);
    assert_eq!(idle.sortino_ratio, None);
    assert_eq!(idle.calmar_ratio, None);

    let (open, buys) = run(vec![100.0, 110.0, 120.0, 130.0], &dca)?;
    assert_eq!(buys.len(), 1);
    assert_eq!(
        (buys[0].side, buys[0].price, buys[0].cash),
        ("buy", 110.0, 900.0)
    );
    assert_eq!(buys[0].quantity, 100.0 / 110.0);
    let expected_equity = 900.0 + 130.0 * (100.0 / 110.0);
    assert!((open.final_value - expected_equity).abs() < 1e-10);
    assert!((open.total_return - (expected_equity / 1000.0 - 1.0)).abs() < 1e-10);
    assert_eq!(open.max_drawdown, 0.0);
    assert_eq!(open.num_trades, 0);
    assert!(open.sharpe_ratio.unwrap().is_finite());
    assert_eq!(open.sortino_ratio, None);
    assert_eq!(open.calmar_ratio, None);

    // A rise above the SMA signals a buy at 100. The next close signals a
    // sale at the following open, which is 90 in the loss and 105 in the win.
    let (loss, loss_orders) = run(vec![100.0, 110.0, 100.0, 90.0], &momentum)?;
    assert_eq!(loss_orders.len(), 2);
    assert_eq!((loss_orders[1].side, loss_orders[1].cash), ("sell", 990.0));
    assert_eq!(loss.equity_curve, vec![1000.0, 1000.0, 1000.0, 990.0]);
    assert_eq!(loss.final_value, 990.0);
    assert!((loss.total_return + 0.01).abs() < 1e-10);
    assert_eq!(loss.max_drawdown, 0.01);
    assert_eq!(loss.trade_log[0].pnl, Some(-10.0));
    assert_eq!(loss.num_trades, 1);
    let expected_excess_return = -0.01 / 3.0 * 8760.0 - 0.03;
    let expected_risk_ratio = expected_excess_return / (0.01 * 2920_f64.sqrt());
    assert!((loss.sharpe_ratio.unwrap() - expected_risk_ratio).abs() < 1e-10);
    assert!((loss.sortino_ratio.unwrap() - expected_risk_ratio).abs() < 1e-10);
    assert!((loss.calmar_ratio.unwrap() - (0.99_f64.powf(2920.0) - 1.0) / 0.01).abs() < 1e-10);

    let (win, win_orders) = run(vec![100.0, 110.0, 100.0, 105.0], &momentum)?;
    assert_eq!(win_orders.len(), 2);
    assert_eq!((win_orders[1].side, win_orders[1].cash), ("sell", 1005.0));
    assert_eq!(win.equity_curve, vec![1000.0, 1000.0, 1000.0, 1005.0]);
    assert_eq!(win.final_value, 1005.0);
    assert!((win.total_return - 0.005).abs() < 1e-10);
    assert_eq!(win.max_drawdown, 0.0);
    assert_eq!(win.trade_log[0].pnl, Some(5.0));
    assert_eq!(win.num_trades, 1);
    assert!(win.sharpe_ratio.unwrap().is_finite());
    assert_eq!(win.sortino_ratio, None);
    assert_eq!(win.calmar_ratio, None);

    for (result, rate, factor) in [
        (&idle, None, None),
        (&open, None, None),
        (&loss, Some(0.0), Some(ProfitFactor::Finite(0.0))),
        (&win, Some(1.0), Some(ProfitFactor::Infinite)),
    ] {
        assert_eq!(result.win_rate, rate);
        assert_eq!(result.profit_factor, factor);
        let reloaded: BacktestResult = serde_json::from_value(serde_json::to_value(result)?)?;
        assert_eq!(reloaded.profit_factor, factor);
    }
    Ok(())
}

#[test]
fn test_simple_backtest() {
    let prices: Vec<f64> = (0..100).map(|i| 100.0 + i as f64 * 0.1).collect();
    let series = make_series(prices);
    let strategy = Strategy::DCA {
        interval_hours: 10,
        amount: 50.0,
    };
    let bt = Backtester::new(BacktestConfig::default());
    let result = bt.run(&series, &strategy).unwrap();

    // DCA only buys (no sells), so num_trades = 0 (completed round-trips).
    // Verify equity growth instead.
    assert_eq!(result.num_trades, 0);
    assert!(result.final_value > result.initial_capital);
    assert!(result.total_return > 0.0);
}

#[test]
fn test_momentum_backtest() {
    // Extend series to ensure complete round-trip with causal execution:
    // - Signal at bar i uses bar i close, executes at bar i+1 open
    // - Need enough bars for: buy signal -> buy execution -> sell signal -> sell execution
    let prices = vec![
        100.0, 101.0, 102.0, 110.0, 115.0, 120.0, 125.0, 130.0, // uptrend
        125.0, 120.0, 115.0, 110.0, 105.0, 100.0, 95.0, 90.0, // downtrend triggers sell
        90.0, 90.0, 90.0, 90.0, // flat tail for execution
    ];
    let series = make_series(prices);
    let strategy = Strategy::MomentumSMA {
        lookback: 3,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig::default());
    let result = bt.run(&series, &strategy).unwrap();

    // Should have entered and exited (one completed round-trip = 1 trade)
    assert_eq!(result.num_trades, 1);
}

// CF-015: First-bar costs omitted from performance.
// Initial capital must be the configured starting capital, not the first
// post-trade equity. Regression test: flat $100 bars, DCA buys $100 once
// with 10% fee on $1000 capital. Expected: initial=1000, final=990, return=-1%.
#[test]
fn test_cf015_first_bar_costs_included() {
    // 1500 flat bars at $100
    let prices = vec![100.0; 1500];
    let series = make_series(prices);
    // DCA interval 9999 > 1500 bars => only first bar buys
    let strategy = Strategy::DCA {
        interval_hours: 9999,
        amount: 100.0,
    };
    let config = BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.1,
        slippage: 0.0,
        risk_free_rate: 0.03,
        ..Default::default()
    };
    let bt = Backtester::new(config);
    let result = bt.run(&series, &strategy).unwrap();

    // Configured initial capital retained
    assert_eq!(result.initial_capital, 1000.0);
    // First-bar fee: $100 buy at 10% fee => $110 cost => final equity $990
    assert!(
        (result.final_value - 990.0).abs() < 1e-9,
        "final_value={}",
        result.final_value
    );
    // Return = -1% (990 - 1000) / 1000
    assert!(
        (result.total_return - (-0.01)).abs() < 1e-9,
        "total_return={}",
        result.total_return
    );
}

#[test]
fn fills_at_next_open_and_reconciles_net_pnl() {
    let mut series = make_series(vec![100.0, 120.0, 125.0, 80.0, 90.0]);
    series.bars[2].open = 100.0;
    series.bars[2].low = 100.0;
    series.bars[4].open = 110.0;
    series.bars[4].high = 110.0;
    let strategy = Strategy::MomentumSMA {
        lookback: 2,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.01,
        slippage: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let result = bt.run(&series, &strategy).unwrap();
    assert_eq!(result.trade_log.len(), 1);
    let trade = &result.trade_log[0];
    assert_eq!(trade.entry_time, series.bars[2].timestamp);
    assert_eq!(trade.exit_time, Some(series.bars[4].timestamp));
    assert_eq!(trade.quantity, 1.0);
    assert_eq!(trade.entry_price, 101.0);
    assert!((trade.exit_price.unwrap() - 108.9).abs() < 1e-9);
    assert!((trade.pnl.unwrap() - 7.9).abs() < 1e-9);
    assert!((result.final_value - 1007.9).abs() < 1e-9);
    assert_eq!(&result.equity_curve[..4], &[1000.0, 1000.0, 1024.0, 979.0]);

    // Truncating before the sell fill leaves the position marked at the last close.
    series.bars.pop();
    let prefix = bt.run(&series, &strategy).unwrap();
    assert_eq!(prefix.equity_curve, result.equity_curve[..4]);
    assert!(prefix.trade_log.is_empty());

    let poor = Backtester::new(BacktestConfig {
        initial_capital: 100.0,
        ..bt.config
    });
    let rejected = poor.run(&series, &strategy).unwrap();
    assert_eq!(rejected.equity_curve, vec![100.0; 4]);
    assert!(rejected.trade_log.is_empty());
}

#[test]
fn minimum_allows_exact_buy_and_preserves_position_on_small_exit() {
    let series = make_series(vec![100.0, 120.0, 100.0, 80.0, 70.0]);
    let strategy = Strategy::MomentumSMA {
        lookback: 2,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        slippage: 0.0,
        trading_fee: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let budget = BuyBudget {
        min_notional: Some(100.0),
        ..BuyBudget::default()
    };
    let mut events = Vec::new();
    let result = bt
        .run_with_budget(&series, &strategy, &budget, |e| {
            events.push((e.side, e.status, e.cash));
            Ok(())
        })
        .unwrap();
    assert_eq!(events[0], ("buy", "filled", 900.0));
    assert_eq!(events[1], ("sell", "below_min_notional", 900.0));
    assert!(result.trade_log.is_empty());
    assert_eq!(result.final_value, 970.0);
}

#[test]
fn dip_reserve_carries_over_and_fills_at_the_next_open() {
    let mut prices = vec![100.0; 51];
    prices[23..].fill(90.0);
    prices[47] = 120.0;
    let series = make_series(prices);
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 100.0,
        trading_fee: 0.0,
        slippage: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let strategy = Strategy::DipDCA {
        daily_allocation: 10.0,
        lookback_hours: 24,
        drop_fraction: 0.1,
    };
    let budget = BuyBudget {
        min_notional: Some(25.0),
        ..BuyBudget::default()
    };
    let mut fills = Vec::new();
    let result = bt
        .run_with_budget(&series, &strategy, &budget, |event| {
            if event.status == "filled" {
                fills.push((event.signal_time, event.execution_time, event.cash));
            }
            Ok(())
        })
        .unwrap();
    assert_eq!(
        fills,
        vec![(series.bars[48].timestamp, series.bars[49].timestamp, 70.0)]
    );
    assert!(result.below_minimum_buys > 0);
    assert_eq!(result.dip_reserve, Some(0.0));
    assert_eq!(result.final_value, 100.0);
}

#[test]
fn refuses_irregular_bars_and_accepts_one_bar() {
    let mut series = make_series(vec![100.0; 3]);
    let bt = Backtester::default();
    let strategy = Strategy::DCA {
        interval_hours: 1,
        amount: 100.0,
    };
    series.bars.remove(1);
    assert!(bt.run(&series, &strategy).is_err());
    series.bars.pop();
    let result = bt.run(&series, &strategy).unwrap();
    assert_eq!(result.final_value, bt.config.initial_capital);
    assert_eq!(result.total_return, 0.0);
}

#[test]
fn single_position_buys_while_holding_are_not_journaled() {
    let series = make_series(vec![100.0, 100.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0]);
    let strategy = Strategy::MomentumSMA {
        lookback: 2,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.0,
        slippage: 0.0,
        risk_free_rate: 0.0,
        ..Default::default()
    });
    let mut events = Vec::new();
    let result = bt
        .run_with_budget(&series, &strategy, &BuyBudget::default(), |e| {
            events.push((e.side, e.status));
            Ok(())
        })
        .unwrap();
    assert_eq!(events, vec![("buy", "filled")]);
    assert_eq!(result.skipped_buys, 0);
}

#[test]
fn sell_while_flat_is_not_journaled() {
    let series = make_series(vec![100.0, 100.0, 100.0, 90.0, 80.0, 70.0]);
    let strategy = Strategy::MomentumSMA {
        lookback: 2,
        buy_threshold: 0.01,
        sell_threshold: 0.01,
    };
    let bt = Backtester::default();
    let mut events = Vec::new();
    let result = bt
        .run_with_budget(&series, &strategy, &BuyBudget::default(), |e| {
            events.push((e.side, e.status));
            Ok(())
        })
        .unwrap();
    assert!(events.is_empty());
    assert_eq!(result.skipped_buys, 0);
}

#[test]
fn vol_adjusted_dca_rejects_invalid_settings_before_simulation() {
    let series = make_series(vec![100.0; 30]);
    let bt = Backtester::default();
    let invalid = [
        (0.0, 24, 2.0, 10.0),
        (f64::NAN, 24, 2.0, 10.0),
        (-1.0, 24, 2.0, 10.0),
        (1.0, 0, 2.0, 10.0),
        (1.0, 24, -0.5, 10.0),
        (1.0, 24, f64::INFINITY, 10.0),
        (1.0, 24, 2.0, -1.0),
        (1.0, 24, 2.0, f64::NAN),
        (1.0, 24, 2.0, f64::INFINITY),
    ];
    for (base_amount, vol_lookback, vol_multiplier_max, vol_scale) in invalid {
        let strategy = Strategy::VolAdjustedDCA {
            base_amount,
            vol_lookback,
            vol_multiplier_max,
            vol_scale,
        };
        assert!(bt.run(&series, &strategy).is_err(), "{strategy:?}");
    }
}

fn flow_backtester(cash_flows: Vec<CashFlow>) -> Backtester {
    Backtester::new(BacktestConfig {
        initial_capital: 1000.0,
        trading_fee: 0.0,
        slippage: 0.0,
        cash_flows,
        ..Default::default()
    })
}

fn flow(series: &PriceSeries, index: usize, amount: f64) -> CashFlow {
    CashFlow {
        timestamp: series.bars[index].timestamp,
        amount,
    }
}

#[test]
fn deposit_changes_cash_not_return() -> Result<()> {
    let series = make_series(vec![100.0; 10]);
    let bt = flow_backtester(vec![flow(&series, 5, 1000.0)]);
    let strategy = Strategy::DCA {
        interval_hours: 10_000,
        amount: 100.0,
    };
    let mut ledger = Vec::new();
    let result = bt.run_with_budget(&series, &strategy, &BuyBudget::default(), |event| {
        ledger.push(event);
        Ok(())
    })?;
    let metrics = result.cash_flow_metrics.unwrap();
    assert_eq!(result.final_value, 2000.0);
    assert_eq!(result.executed_orders, Some(1));
    assert_eq!(metrics.twr, 0.0);
    assert_eq!(result.max_drawdown, 0.0);
    assert_eq!(result.ulcer_index, 0.0);
    assert_eq!(result.sharpe_ratio, None);
    assert!(metrics.xirr.unwrap().abs() < 1e-9);
    let [buy, deposit] = &ledger[..] else {
        panic!("Expected one buy and one deposit")
    };
    assert_eq!((deposit.side, deposit.status), ("deposit", "external"));
    assert_eq!(deposit.execution_time, series.bars[5].timestamp);
    assert_eq!(deposit.cash, buy.cash + 1000.0);
    assert_eq!(
        (deposit.price, deposit.quantity, deposit.fee),
        (0.0, 1000.0, 0.0)
    );
    assert!(
        !serde_json::to_value(flow_backtester(vec![]).run(&series, &strategy)?)?
            .as_object()
            .unwrap()
            .contains_key("cash_flow_metrics")
    );
    Ok(())
}

#[test]
fn return_with_deposit_and_growth() -> Result<()> {
    let mut series = make_series([vec![100.0; 6], vec![110.0; 5]].concat());
    series.bars[6].open = 100.0;
    series.bars[6].low = 100.0;
    let result = flow_backtester(vec![flow(&series, 6, 1000.0)]).run(
        &series,
        &Strategy::DCA {
            interval_hours: 10_000,
            amount: 1000.0,
        },
    )?;
    assert_eq!(result.equity_curve[6], 2100.0);
    assert!((result.total_return - 1.1).abs() < 1e-12);
    assert!((result.cash_flow_metrics.unwrap().twr - 0.05).abs() < 1e-12);
    Ok(())
}

#[test]
fn open_linked_twr_marks_holdings_before_a_withdrawal() -> Result<()> {
    let series = make_series(vec![100.0, 100.0, 200.0]);
    let mut bt = flow_backtester(vec![flow(&series, 2, -600.0)]);
    let strategy = Strategy::DCA {
        interval_hours: 10_000,
        amount: 400.0,
    };
    let legacy = bt.run(&series, &strategy)?;
    bt.config.twr_method = TwrMethod::OpenLinkedV2;
    let linked = bt.run(&series, &strategy)?;
    assert_eq!(linked.equity_curve, [1000.0, 1000.0, 800.0]);
    assert_eq!(linked.equity_curve, legacy.equity_curve);
    assert_eq!(legacy.cash_flow_metrics.unwrap().twr, 1.0);
    // 600 cash + 800 of holdings at the open before the withdrawal;
    // all subsequent equity is unchanged relative to the post-flow mark.
    assert!((linked.cash_flow_metrics.unwrap().twr - 0.4).abs() < 1e-12);
    Ok(())
}

#[test]
fn open_linked_twr_handles_an_empty_account_then_refunding() -> Result<()> {
    let series = make_series(vec![100.0, 110.0, 150.0, 150.0]);
    let mut bt = flow_backtester(vec![flow(&series, 1, -1000.0), flow(&series, 3, 300.0)]);
    bt.config.twr_method = TwrMethod::OpenLinkedV2;
    let result = bt.run(
        &series,
        &Strategy::DCA {
            interval_hours: 10_000,
            amount: 50.0,
        },
    )?;
    assert_eq!(result.equity_curve, [1000.0, 0.0, 0.0, 300.0]);
    assert_eq!(result.cash_flow_metrics.unwrap().twr, 0.0);
    assert_eq!(result.max_drawdown, 0.0);
    Ok(())
}

#[test]
fn open_linked_twr_tracks_holdings_when_cash_is_redeposited_at_a_gap() -> Result<()> {
    let series = make_series(vec![100.0, 100.0, 100.0, 200.0]);
    let mut bt = flow_backtester(vec![flow(&series, 2, -600.0), flow(&series, 3, 400.0)]);
    bt.config.twr_method = TwrMethod::OpenLinkedV2;
    let result = bt.run(
        &series,
        &Strategy::DCA {
            interval_hours: 10_000,
            amount: 400.0,
        },
    )?;
    assert_eq!(result.equity_curve, [1000.0, 1000.0, 400.0, 1200.0]);
    // Four units stay invested as cash falls to zero. They double before the refund.
    assert_eq!(result.cash_flow_metrics.unwrap().twr, 1.0);
    Ok(())
}

#[test]
fn open_linked_twr_keeps_opening_fill_fees_in_performance() -> Result<()> {
    let series = make_series(vec![100.0, 100.0, 200.0]);
    let mut bt = flow_backtester(vec![flow(&series, 2, 101.0)]);
    bt.config.initial_capital = 101.0;
    bt.config.trading_fee = 0.01;
    bt.config.twr_method = TwrMethod::OpenLinkedV2;
    let result = bt.run(
        &series,
        &Strategy::DCA {
            interval_hours: 1,
            amount: 100.0,
        },
    )?;
    assert_eq!(result.equity_curve, [101.0, 100.0, 300.0]);
    let expected = (100.0 / 101.0) * (200.0 / 100.0) * (300.0 / 301.0) - 1.0;
    assert!((result.cash_flow_metrics.unwrap().twr - expected).abs() < 1e-12);
    Ok(())
}

#[test]
fn open_linked_twr_agrees_with_legacy_on_a_gapless_flow() -> Result<()> {
    let mut series = make_series(vec![100.0, 100.0, 120.0]);
    series.bars[2].open = 100.0;
    series.bars[2].low = 100.0;
    let mut bt = flow_backtester(vec![flow(&series, 2, 100.0)]);
    let strategy = Strategy::DCA {
        interval_hours: 10_000,
        amount: 1000.0,
    };
    let legacy = bt.run(&series, &strategy)?;
    bt.config.twr_method = TwrMethod::OpenLinkedV2;
    let linked = bt.run(&series, &strategy)?;
    assert_eq!(linked.equity_curve, legacy.equity_curve);
    let linked = linked.cash_flow_metrics.unwrap();
    assert!((linked.twr - (1300.0 / 1100.0 - 1.0)).abs() < 1e-12);
    assert_eq!(linked.twr, legacy.cash_flow_metrics.unwrap().twr);
    Ok(())
}

#[test]
fn flows_reconcile_cash_with_trades_and_execute_before_fill() -> Result<()> {
    let mut series = make_series(vec![100.0, 120.0, 125.0, 80.0, 90.0]);
    series.bars[2].open = 100.0;
    series.bars[2].low = 100.0;
    series.bars[4].open = 110.0;
    series.bars[4].high = 110.0;
    let mut bt = flow_backtester(vec![flow(&series, 2, 200.0), flow(&series, 4, -50.0)]);
    bt.config.trading_fee = 0.01;
    let mut ledger = Vec::new();
    let result = bt.run_with_budget(
        &series,
        &Strategy::MomentumSMA {
            lookback: 2,
            buy_threshold: 0.01,
            sell_threshold: 0.01,
        },
        &BuyBudget {
            entry_amount: Some(1100.0),
            ..Default::default()
        },
        |event| {
            ledger.push(event);
            Ok(())
        },
    )?;
    assert_eq!(
        ledger.iter().map(|event| event.side).collect::<Vec<_>>(),
        ["deposit", "buy", "withdrawal", "sell"]
    );
    let cash = ledger.iter().fold(1000.0, |cash, event| {
        let notional = event.price * event.quantity;
        let expected = match event.side {
            "deposit" => cash + event.quantity,
            "withdrawal" => cash - event.quantity,
            "buy" => cash - (notional + event.fee),
            "sell" => cash + (notional - event.fee),
            _ => panic!("unexpected ledger event"),
        };
        assert!((event.cash - expected).abs() < 1e-9);
        expected
    });
    assert!((result.final_value - cash).abs() < 1e-9);
    assert_eq!(result.executed_orders, Some(2));
    let metrics = result.cash_flow_metrics.unwrap();
    assert_eq!(
        (metrics.deposits, metrics.withdrawals, metrics.net_flow),
        (200.0, 50.0, 150.0)
    );
    // The profitable four-hour investment annualizes beyond the XIRR bracket.
    assert_eq!(metrics.xirr, None);
    Ok(())
}

#[test]
fn rejects_invalid_cash_flows_and_excess_withdrawals() {
    let series = make_series(vec![100.0; 10]);
    let strategy = Strategy::DCA {
        interval_hours: 10_000,
        amount: 1000.0,
    };
    let mut off_bar = flow(&series, 5, 1.0);
    off_bar.timestamp += chrono::Duration::minutes(1);
    for (flows, message) in [
        (vec![flow(&series, 5, 0.0)], "finite, non-zero amount"),
        (vec![flow(&series, 5, f64::NAN)], "finite, non-zero amount"),
        (vec![off_bar], "does not match an execution bar"),
        (
            vec![flow(&series, 0, 1.0)],
            "the first bar is the initial valuation",
        ),
        (
            vec![flow(&series, 2, 1.0), flow(&series, 2, 1.0)],
            "strictly increasing",
        ),
        (
            vec![flow(&series, 2, -1.0)],
            "Withdrawal of 1 at 1970-01-01 02:00:00 UTC exceeds cash 0",
        ),
    ] {
        let error = flow_backtester(flows).run(&series, &strategy).unwrap_err();
        assert!(error.to_string().contains(message), "{error}");
    }
}

#[test]
fn flow_does_not_change_reserve_at_day_rollover() -> Result<()> {
    let series = make_series(vec![100.0; 25]);
    let strategy = Strategy::DipDCA {
        daily_allocation: 100.0,
        lookback_hours: 2,
        drop_fraction: 0.10,
    };
    let result = flow_backtester(vec![flow(&series, 24, -950.0)]).run(&series, &strategy)?;
    assert_eq!(result.dip_reserve, Some(200.0));
    assert_eq!(result.max_drawdown, 0.0);
    assert_eq!(result.ulcer_index, 0.0);
    assert_eq!(result.final_value, 50.0);
    assert_eq!(result.cash_flow_metrics.unwrap().twr, 0.0);
    Ok(())
}

#[test]
fn walk_forward_filters_to_each_windows_execution_bars() -> Result<()> {
    let series = make_series(vec![100.0; 2160]);
    let bt = flow_backtester(vec![flow(&series, 721, 25.0), flow(&series, 1441, 50.0)]);
    let strategy = |_, _| Strategy::DCA {
        interval_hours: 10_000,
        amount: 1000.0,
    };
    let results = bt.walk_forward(
        &series,
        strategy,
        &WalkForwardConfig {
            train_months: 1,
            test_months: 1,
            step_months: 1,
        },
    )?;
    let [first, second] = &results.out_of_sample_results[..] else {
        panic!("Expected two windows")
    };
    assert_eq!(first.cash_flow_metrics.as_ref().unwrap().deposits, 25.0);
    assert_eq!(second.cash_flow_metrics.as_ref().unwrap().deposits, 50.0);
    assert_eq!(first.final_value, 1025.0);
    assert_eq!(second.final_value, 1050.0);
    Ok(())
}

#[test]
fn walk_forward_rejects_flows_never_used() {
    let series = make_series(vec![100.0; 2960]);
    let config = WalkForwardConfig {
        train_months: 1,
        test_months: 1,
        step_months: 2,
    };
    for index in [100, 720, 1440, 2160, 2959] {
        let bt = flow_backtester(vec![flow(&series, index, 25.0)]);
        let error = bt
            .walk_forward(&series, |_, _| unreachable!(), &config)
            .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("does not match an execution bar in any walk-forward test window"),
            "{error}"
        );
    }
}

#[test]
fn overlapping_window_initial_bar_can_execute_in_earlier_window() -> Result<()> {
    let series = make_series(vec![100.0; 2880]);
    let bt = flow_backtester(vec![flow(&series, 1440, 25.0)]);
    let result = bt.walk_forward(
        &series,
        |_, _| Strategy::DCA {
            interval_hours: 10_000,
            amount: 1000.0,
        },
        &WalkForwardConfig {
            train_months: 1,
            test_months: 2,
            step_months: 1,
        },
    )?;
    assert_eq!(result.out_of_sample_results[0].final_value, 1025.0);
    assert!(result.out_of_sample_results[1].cash_flow_metrics.is_none());
    Ok(())
}

#[test]
fn withdrawal_caps_dip_buy_to_available_cash() -> Result<()> {
    let mut series = make_series([vec![100.0; 24], vec![80.0; 2]].concat());
    series.bars[24].open = 100.0;
    series.bars[24].high = 100.0;
    let strategy = Strategy::DipDCA {
        daily_allocation: 100.0,
        lookback_hours: 2,
        drop_fraction: 0.10,
    };
    let mut bt = flow_backtester(vec![flow(&series, 24, -950.0)]);
    bt.config.trading_fee = 0.01;
    let mut ledger = Vec::new();
    let result = bt.run_with_budget(&series, &strategy, &BuyBudget::default(), |event| {
        assert!(event.cash >= 0.0);
        ledger.push(event);
        Ok(())
    })?;
    let [withdrawal, buy] = &ledger[..] else {
        panic!("Expected one withdrawal and one buy")
    };
    assert_eq!((withdrawal.side, withdrawal.cash), ("withdrawal", 50.0));
    assert_eq!((buy.side, buy.status, buy.cash), ("buy", "filled", 0.0));
    assert!((buy.quantity * buy.price + buy.fee - 50.0).abs() < 1e-12);
    assert_eq!(result.dip_reserve, Some(150.0));
    Ok(())
}

#[test]
fn asset_weight_excludes_unfunded_bars() -> Result<()> {
    let series = make_series(vec![100.0; 5]);
    let bt = flow_backtester(vec![flow(&series, 1, -1000.0), flow(&series, 3, 1000.0)]);
    let result = bt.run(
        &series,
        &Strategy::DCA {
            interval_hours: 1,
            amount: 1000.0,
        },
    )?;
    assert_eq!(result.equity_curve, [1000.0, 0.0, 0.0, 1000.0, 1000.0]);
    assert_eq!(result.mean_asset_weight, Some(2.0 / 3.0));
    Ok(())
}
