use super::super::{
    BacktestConfig, BacktestResult, Backtester, BuyBudget, ExecutionPolicy, OrderEvent, Remainder,
    StrategyRun,
};
use crate::data::{Bar, PriceSeries};
use crate::strategy::{BarContext, PositionPolicy, Signal, StrategyRuntime};
use chrono::{TimeZone, Timelike, Utc};

struct Scripted(Vec<Signal>);

impl StrategyRuntime for Scripted {
    fn on_bar(&mut self, context: &BarContext<'_>) -> Signal {
        self.0.get(context.index).copied().unwrap_or(Signal::Hold)
    }
}

fn fixture() -> PriceSeries {
    PriceSeries::from_path(
        std::path::Path::new(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../data/thin-volume-hourly.csv"
        )),
        "TEST".into(),
    )
    .unwrap()
}

fn near(actual: f64, expected: f64) {
    assert!((actual - expected).abs() <= 1e-9, "{actual} != {expected}");
}

fn reconcile(series: &PriceSeries, result: &BacktestResult, orders: &[OrderEvent]) {
    let mut cash = result.initial_capital;
    let mut position = 0.0;
    let mut orders = orders.iter().peekable();
    let mut fills = 0;
    for (bar, equity) in series.bars.iter().zip(&result.equity_curve) {
        while let Some(order) = orders.next_if(|o| o.execution_time == bar.timestamp) {
            let quantity = if order.side == "buy" {
                order.quantity
            } else {
                -order.quantity
            };
            cash -= quantity * order.price + order.fee;
            position += quantity;
            near(cash, order.cash);
            fills += usize::from(order.quantity > 0.0);
        }
        near((equity - cash) / bar.close, position);
        near(*equity, cash + position * bar.close);
    }
    assert!(orders.next().is_none());
    assert_eq!(result.executed_orders, Some(fills));
}

fn simulate(
    series: &PriceSeries,
    signals: Vec<Signal>,
    remainder: Remainder,
    budget: BuyBudget,
    fee: f64,
    allocation: Option<f64>,
) -> (Vec<OrderEvent>, BacktestResult) {
    simulate_version(1, series, signals, remainder, budget, fee, allocation)
}

fn simulate_version(
    version: u32,
    series: &PriceSeries,
    signals: Vec<Signal>,
    remainder: Remainder,
    budget: BuyBudget,
    fee: f64,
    allocation: Option<f64>,
) -> (Vec<OrderEvent>, BacktestResult) {
    let config = BacktestConfig {
        execution: ExecutionPolicy::VolumeCapped {
            version,
            participation: 0.5,
            remainder,
        },
        slippage: 0.0,
        trading_fee: fee,
        ..Default::default()
    };
    let mut run = StrategyRun::benchmark("Scripted", Box::new(Scripted(signals)));
    run.allocation = allocation;
    let mut ledger = Vec::new();
    let result = Backtester::new(config)
        .run_with_runtime(
            series,
            run,
            &budget,
            0,
            |event| {
                ledger.push(event);
                Ok(())
            },
            |_| {},
        )
        .unwrap();
    reconcile(series, &result, &ledger);
    (ledger, result)
}

fn assert_rows(orders: &[OrderEvent], rows: &[(u32, u32, &str, &str, f64, f64, f64)]) {
    assert_eq!(orders.len(), rows.len());
    for (order, &(signal, exec, side, status, price, quantity, cash)) in orders.iter().zip(rows) {
        assert_eq!(order.signal_time.hour(), signal);
        assert_eq!(order.execution_time.hour(), exec);
        assert_eq!((order.side, order.status), (side, status));
        near(order.price, price);
        near(order.quantity, quantity);
        near(order.cash, cash);
    }
}

const BUY: Signal = Signal::Buy { amount: 100.0 };
const SELL: Signal = Signal::Sell { amount: f64::MAX };
const CARRY: Remainder = Remainder::Carry { max_bars: 2 };

#[test]
fn carry_expires_after_two_extra_opens_and_ignores_same_side_signals() {
    for signals in [vec![BUY], vec![BUY, BUY, BUY]] {
        let (ledger, _) = simulate(&fixture(), signals, CARRY, BuyBudget::default(), 0.0, None);
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                (0, 2, "buy", "partial", 10.0, 1.0, 9970.0),
                (0, 3, "buy", "expired", 10.0, 0.0, 9970.0),
            ],
        );
    }
}

#[test]
fn cancel_expires_at_the_first_open() {
    let (ledger, _) = simulate(
        &fixture(),
        vec![BUY],
        Remainder::Cancel,
        BuyBudget::default(),
        0.0,
        None,
    );
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
            (0, 1, "buy", "expired", 10.0, 0.0, 9980.0),
        ],
    );
}

#[test]
fn opposite_signal_cancels_the_remainder_and_shares_the_open_capacity() {
    let (ledger, _) = simulate(
        &fixture(),
        vec![BUY, SELL],
        CARRY,
        BuyBudget::default(),
        0.0,
        None,
    );
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
            (0, 2, "buy", "partial", 10.0, 1.0, 9970.0),
            (0, 2, "buy", "cancelled", 10.0, 0.0, 9970.0),
            (1, 4, "sell", "filled", 10.0, 3.0, 10000.0),
        ],
    );
}

#[test]
fn v2_cancels_the_carried_buy_before_the_fresh_sell_uses_full_capacity() {
    let mut series = fixture();
    series.bars[1].volume = 4.0;
    for version in [1, 2] {
        let (ledger, _) = simulate_version(
            version,
            &series,
            vec![BUY, SELL],
            CARRY,
            BuyBudget::default(),
            0.0,
            None,
        );
        let expected: &[_] = if version == 1 {
            &[
                (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                (0, 2, "buy", "partial", 10.0, 2.0, 9960.0),
                (0, 2, "buy", "cancelled", 10.0, 0.0, 9960.0),
                (1, 4, "sell", "filled", 10.0, 4.0, 10000.0),
            ]
        } else {
            &[
                (0, 1, "buy", "partial", 10.0, 2.0, 9980.0),
                (0, 2, "buy", "cancelled", 10.0, 0.0, 9980.0),
                (1, 2, "sell", "filled", 10.0, 2.0, 10000.0),
            ]
        };
        assert_rows(&ledger, expected);
        assert_eq!(
            ledger
                .iter()
                .find(|order| order.status == "cancelled")
                .unwrap()
                .fee,
            0.0
        );
    }
}

#[test]
fn v2_cancels_the_carried_sell_before_the_fresh_buy_uses_full_capacity() {
    let mut series = fixture();
    series.bars[0].volume = 20.0;
    series.bars[2].volume = 8.0;
    for (fresh, allocation) in [
        (Signal::Buy { amount: 40.0 }, None),
        (Signal::BuyReserve, Some(140.0)),
    ] {
        let (ledger, _) = simulate_version(
            2,
            &series,
            vec![BUY, SELL, fresh],
            CARRY,
            BuyBudget::default(),
            0.0,
            allocation,
        );
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
                (1, 2, "sell", "partial", 10.0, 1.0, 9910.0),
                (1, 3, "sell", "cancelled", 10.0, 0.0, 9910.0),
                (2, 3, "buy", "filled", 10.0, 4.0, 9870.0),
            ],
        );
    }
}

#[test]
fn partial_sell_carries_quantity_across_a_price_change() {
    let mut series = fixture();
    series.bars[0].volume = 20.0;
    series.bars[2].volume = 18.0;
    let bar = &mut series.bars[3];
    bar.open = 15.0;
    bar.high = 15.0;
    for version in [1, 2] {
        for signals in [vec![BUY, SELL], vec![BUY, SELL, SELL]] {
            let (ledger, _) = simulate_version(
                version,
                &series,
                signals,
                CARRY,
                BuyBudget::default(),
                0.01,
                None,
            );
            assert_rows(
                &ledger,
                &[
                    (0, 1, "buy", "filled", 10.0, 10.0, 9899.0),
                    (1, 2, "sell", "partial", 10.0, 1.0, 9908.9),
                    (1, 3, "sell", "filled", 15.0, 9.0, 10042.55),
                ],
            );
        }
    }
}

#[test]
fn small_volume_sales_debit_the_position_for_every_fill() {
    let mut series = fixture();
    series.bars[1].volume = 1e-9;
    let (ledger, result) = simulate(
        &series,
        vec![Signal::Buy { amount: 10.0 }, SELL],
        Remainder::Cancel,
        BuyBudget::default(),
        0.0,
        None,
    );
    assert_eq!(ledger[1].quantity, 5e-10);
    assert_eq!(result.trade_log.len(), 1);
    assert_eq!(result.trade_log[0].quantity, ledger[1].quantity);
}

#[test]
fn partial_reserve_buy_uses_only_the_filled_cost() {
    let (ledger, result) = simulate(
        &fixture(),
        vec![Signal::BuyReserve],
        Remainder::Cancel,
        BuyBudget::default(),
        0.01,
        Some(100.0),
    );
    near(ledger[0].fee, 0.2);
    near(result.dip_reserve.unwrap(), 79.8);
}

#[test]
fn partial_buy_spends_only_the_filled_daily_allowance() {
    let mut series = fixture();
    series.bars[1].volume = 20.0;
    for include_fees in [true, false] {
        let budget = BuyBudget {
            daily_limit: Some(50.0),
            include_fees,
            ..Default::default()
        };
        let (orders, _) = simulate(
            &series,
            vec![BUY, BUY, BUY],
            Remainder::Cancel,
            budget,
            0.01,
            None,
        );
        assert_eq!(
            orders.iter().map(|o| o.status).collect::<Vec<_>>(),
            ["partial", "expired", "filled", "daily_limit"]
        );
        let spent = orders
            .iter()
            .map(|o| o.price * o.quantity + if include_fees { o.fee } else { 0.0 })
            .sum();
        near(spent, 50.0);
    }
}

#[test]
fn invalid_volume_policies_fail_before_simulation() {
    for (version, participation, max_bars) in [
        (0, 0.5, 1),
        (3, 0.5, 1),
        (1, 0.0, 1),
        (1, 1.5, 1),
        (1, 0.5, 0),
        (1, 0.5, 1001),
    ] {
        let config = BacktestConfig {
            execution: ExecutionPolicy::VolumeCapped {
                version,
                participation,
                remainder: Remainder::Carry { max_bars },
            },
            ..Default::default()
        };
        let run = StrategyRun::benchmark("invalid", Box::new(Scripted(vec![BUY])));
        assert!(
            Backtester::new(config)
                .run_with_runtime(
                    &fixture(),
                    run,
                    &BuyBudget::default(),
                    0,
                    |_| panic!("unexpected order"),
                    |_| panic!("simulation started")
                )
                .is_err()
        );
    }
}

#[test]
fn buy_signal_with_reserve_caps_notional_and_matches_cash_debit() {
    let bar = |hour: u32, price: f64| Bar {
        timestamp: Utc.with_ymd_and_hms(2025, 1, 1, hour, 0, 0).unwrap(),
        open: price,
        high: price,
        low: price,
        close: price,
        volume: 1.0,
    };
    let series = PriceSeries {
        symbol: "TEST".into(),
        bars: vec![bar(0, 100.0), bar(1, 100.0)],
    };
    let config = BacktestConfig {
        initial_capital: 1_000.0,
        trading_fee: 0.01,
        slippage: 0.0,
        ..BacktestConfig::default()
    };
    let reserve = 100.0;

    for include_fees in [false, true] {
        let mut orders: Vec<OrderEvent> = Vec::new();
        let result = Backtester::new(config.clone())
            .run_with_runtime(
                &series,
                StrategyRun {
                    name: "CustomReserve",
                    strategy: None,
                    runtime: Box::new(Scripted(vec![Signal::Buy { amount: 500.0 }])),
                    position_policy: PositionPolicy::Accumulate,
                    allocation: Some(reserve),
                },
                &BuyBudget {
                    include_fees,
                    ..BuyBudget::default()
                },
                0,
                |event| {
                    orders.push(event);
                    Ok(())
                },
                |_| {},
            )
            .unwrap();

        reconcile(&series, &result, &orders);
        assert_eq!(orders.len(), 1);
        let order = &orders[0];
        assert_eq!(order.status, "filled");
        let debited = config.initial_capital - order.cash;
        assert!(
            debited <= reserve + 1e-12,
            "debited {debited} exceeded reserve {reserve}"
        );
        let paid_for = order.quantity * order.price + order.fee;
        assert!(
            (debited - paid_for).abs() < 1e-9,
            "debited {debited} did not match quantity * price + fee ({paid_for})"
        );
        assert_eq!(result.dip_reserve, Some(0.0));
    }
}
