use chrono::{DateTime, Utc};
use proptest::prelude::*;
use proptest::test_runner::{FileFailurePersistence, RngSeed, TestCaseResult};
use qbt_engine::backtest::{
    BacktestConfig, Backtester, BuyBudget, ExecutionPolicy, MinNotionalScope, Remainder,
};
use qbt_engine::data::{Bar, PriceSeries};
use qbt_engine::strategy::{
    PositionPolicy, Strategy as EngineStrategy,
    dsl::{Entry, Exit, Expr, Field, RuleDocument, SCHEMA},
};

fn series() -> impl proptest::strategy::Strategy<Value = PriceSeries> {
    (
        0..24_i64,
        prop::collection::vec(
            (50..151_u32, 50..151_u32, 0..10_u32, 0..10_u32, 0..20_u32),
            26..72,
        ),
    )
        .prop_map(|(start_hour, raw)| PriceSeries {
            symbol: "PROP".into(),
            bars: raw
                .into_iter()
                .enumerate()
                .map(|(i, (open, close, lower, upper, volume))| {
                    let close = match i {
                        // Guarantee a round trip for NextOpen rather than allowing an empty ledger.
                        0 => 110,
                        1 => 90,
                        _ => close,
                    };
                    Bar {
                        timestamp: DateTime::<Utc>::from_timestamp(
                            1_704_067_200 + (start_hour + i as i64) * 3600,
                            0,
                        )
                        .unwrap(),
                        open: f64::from(open),
                        close: f64::from(close),
                        high: f64::from(open.max(close) + upper),
                        low: f64::from(open.min(close) - lower),
                        volume: f64::from(volume) / 4.0,
                    }
                })
                .collect(),
        })
}

fn rule(amount: f64) -> EngineStrategy {
    let close = || {
        Box::new(Expr::Field {
            field: Field::Close,
            offset: 0,
        })
    };
    let threshold = || Box::new(Expr::Const { value: 100.0 });
    EngineStrategy::Rule(RuleDocument {
        schema: SCHEMA.into(),
        name: "LedgerProperty".into(),
        revision: 1,
        position: PositionPolicy::Accumulate,
        entry: Entry {
            when: Expr::Gt {
                left: close(),
                right: threshold(),
            },
            amount,
        },
        exit: Some(Exit {
            when: Expr::Lt {
                left: close(),
                right: threshold(),
            },
        }),
    })
}

fn tolerance(scale: f64) -> f64 {
    // At most a few hundred arithmetic operations with moderate finite inputs.
    1e-10 * scale.abs().max(1.0)
}

fn check_ledger(
    series: &PriceSeries,
    config: &BacktestConfig,
    strategy: &EngineStrategy,
    budget: &BuyBudget,
) -> TestCaseResult {
    let mut orders = Vec::new();
    let result = Backtester::new(config.clone())
        .run_with_budget(series, strategy, budget, |event| {
            orders.push(event);
            Ok(())
        })
        .map_err(|e| TestCaseError::fail(format!("valid generated run was rejected: {e:#}")))?;

    prop_assert_eq!(result.equity_curve.len(), series.bars.len());
    let mut next = orders.iter().peekable();
    let mut cash = config.initial_capital;
    let mut position: f64 = 0.0;
    let mut day = series.bars[0].timestamp.date_naive();
    let mut day_buy_spend = 0.0;
    let mut fills = [0; 2];
    let limit = budget.daily_limit.unwrap();

    for (i, (bar, &equity)) in series.bars.iter().zip(&result.equity_curve).enumerate() {
        if day != bar.timestamp.date_naive() {
            day = bar.timestamp.date_naive();
            day_buy_spend = 0.0;
        }
        let mut filled_quantity = 0.0;
        while next
            .peek()
            .is_some_and(|event| event.execution_time == bar.timestamp)
        {
            let event = next.next().unwrap();
            let elapsed = (event.execution_time - event.signal_time).num_seconds();
            let maximum_delay = match config.execution {
                ExecutionPolicy::VolumeCapped {
                    remainder: Remainder::Carry { max_bars },
                    ..
                } => 3600 * (1 + i64::from(max_bars)),
                _ => 3600,
            };
            prop_assert!(
                (3600..=maximum_delay).contains(&elapsed) && elapsed % 3600 == 0,
                "invalid signal-to-execution delay: {:?}",
                event
            );
            let signal_index = series
                .bars
                .binary_search_by_key(&event.signal_time, |bar| bar.timestamp)
                .map_err(|_| {
                    TestCaseError::fail(format!("event refers to a nonexistent bar: {event:?}"))
                })?;
            let signal_close = series.bars[signal_index].close;
            // Timestamp ordering alone would miss an implementation that stamps a closed
            // bar's time but evaluates the rule using the execution bar instead.
            prop_assert!(
                matches!(event.side, "buy") && signal_close > 100.0
                    || matches!(event.side, "sell") && signal_close < 100.0,
                "order does not match the rule on its recorded signal bar (close={}): {:?}",
                signal_close,
                event
            );
            prop_assert!(event.price.is_finite() && event.price > 0.0);
            prop_assert!(event.quantity.is_finite() && event.fee.is_finite());
            if matches!(event.status, "filled" | "partial") {
                prop_assert!(event.quantity > 0.0 && event.fee >= 0.0);
                let notional = event.quantity * event.price;
                if let ExecutionPolicy::VolumeCapped {
                    min_notional_scope: MinNotionalScope::Fill,
                    ..
                } = config.execution
                {
                    let minimum = budget.min_notional.unwrap_or_default();
                    prop_assert!(
                        notional >= minimum - tolerance(minimum),
                        "fill below the per-fill minimum: {:?}",
                        event
                    );
                }
                let fee = notional * config.trading_fee;
                prop_assert!((event.fee - fee).abs() <= tolerance(fee));
                filled_quantity += event.quantity;
                match event.side {
                    "buy" => {
                        cash -= notional + event.fee;
                        position += event.quantity;
                        day_buy_spend +=
                            notional + if budget.include_fees { event.fee } else { 0.0 };
                        fills[0] += 1;
                    }
                    "sell" => {
                        cash += notional - event.fee;
                        position -= event.quantity;
                        fills[1] += 1;
                    }
                    side => {
                        return Err(TestCaseError::fail(format!("unexpected fill side: {side}")));
                    }
                }
                let slippage_multiplier = if event.side == "buy" {
                    1.0 + config.slippage
                } else {
                    1.0 - config.slippage
                };
                let expected_price = bar.open * slippage_multiplier;
                prop_assert!((event.price - expected_price).abs() <= tolerance(expected_price));
            } else {
                prop_assert_eq!(event.quantity, 0.0, "non-fill has nonzero quantity");
                prop_assert_eq!(event.fee, 0.0, "non-fill has nonzero fee");
            }
            prop_assert!(event.cash.is_finite() && event.cash >= -tolerance(cash));
            prop_assert!((cash - event.cash).abs() <= tolerance(cash), "{:?}", event);
            prop_assert!(position >= -tolerance(position), "{:?}", event);
        }
        if let ExecutionPolicy::VolumeCapped { participation, .. } = config.execution
            && i > 0
        {
            // The previous, already closed bar supplies liquidity for this open.
            let cap = participation * series.bars[i - 1].volume;
            prop_assert!(filled_quantity <= cap + tolerance(cap));
        }
        prop_assert!(day_buy_spend <= limit + tolerance(limit));
        let marked = cash + position * bar.close;
        prop_assert!(equity.is_finite() && equity >= 0.0);
        prop_assert!(
            (equity - marked).abs() <= tolerance(marked),
            "bar {}: equity {} != reconstructed {}",
            i,
            equity,
            marked
        );
    }

    prop_assert!(
        next.next().is_none(),
        "ledger events out of order or outside the series"
    );
    prop_assert!(
        (result.final_value - result.equity_curve.last().unwrap()).abs()
            <= tolerance(result.final_value)
    );
    prop_assert_eq!(result.executed_orders, Some(fills.into_iter().sum()));
    if config.execution == ExecutionPolicy::NextOpen {
        prop_assert!(
            fills[0] > 0 && fills[1] > 0,
            "test must exercise both sides"
        );
    }
    Ok(())
}

proptest! {
    #![proptest_config({
        let config = ProptestConfig::default();
        ProptestConfig {
            rng_seed: match config.rng_seed {
                RngSeed::Random => RngSeed::Fixed(0x0005_1425_4235),
                fixed => fixed,
            },
            failure_persistence: Some(Box::new(FileFailurePersistence::Direct(concat!(
                env!("CARGO_MANIFEST_DIR"), "/proptest-regressions/properties.txt"
            )))),
            ..config
        }
    })]
    #[test]
    fn ledger_conserves_cash_and_position_and_respects_execution(
        series in series(),
        capital in 150..1000_u32,
        amount in 10..120_u32,
        fee_bp in 0..150_u32,
        slippage_bp in 0..120_u32,
        daily_limit in 20..200_u32,
        include_fees in any::<bool>(),
        participation_percent in 10..101_u32,
        carry_bars in 1..8_u32,
    ) {
        let strategy = rule(f64::from(amount));
        let budget = BuyBudget {
            daily_limit: Some(f64::from(daily_limit)),
            include_fees,
            ..BuyBudget::default()
        };
        let mut config = BacktestConfig {
            initial_capital: f64::from(capital),
            trading_fee: f64::from(fee_bp) / 10_000.0,
            slippage: f64::from(slippage_bp) / 10_000.0,
            ..BacktestConfig::default()
        };
        check_ledger(&series, &config, &strategy, &budget)?;
        for version in [1, 2] {
            for remainder in [Remainder::Cancel, Remainder::Carry { max_bars: carry_bars }] {
                config.execution = ExecutionPolicy::VolumeCapped {
                    version,
                    participation: f64::from(participation_percent) / 100.0,
                    remainder,
                    min_notional_scope: MinNotionalScope::Order,
                };
                check_ledger(&series, &config, &strategy, &budget)?;
            }
            // Derived from the generated inputs so the existing cases keep their seeds.
            let minimum = BuyBudget {
                min_notional: Some(f64::from(amount) / 2.0),
                ..budget.clone()
            };
            for scope in [MinNotionalScope::Order, MinNotionalScope::Fill] {
                config.execution = ExecutionPolicy::VolumeCapped {
                    version,
                    participation: f64::from(participation_percent) / 100.0,
                    remainder: Remainder::Carry { max_bars: carry_bars },
                    min_notional_scope: scope,
                };
                check_ledger(&series, &config, &strategy, &minimum)?;
            }
        }
    }
}
