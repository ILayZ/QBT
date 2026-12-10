use super::super::{
    BacktestConfig, BacktestResult, Backtester, BuyBudget, ExecutionPolicy, MinNotionalScope,
    OrderEvent, Remainder, StrategyRun,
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
            min_notional_scope: MinNotionalScope::Order,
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
fn v2_and_v3_cancel_the_carried_buy_before_the_fresh_sell_uses_full_capacity() {
    let mut series = fixture();
    series.bars[1].volume = 4.0;
    for version in [1, 2, 3] {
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
        (4, 0.5, 1),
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
                min_notional_scope: MinNotionalScope::Order,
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

// Minimum notional scope (#265). Golden ledgers compare the legacy per-order check with the
// per-fill contract on the same tape.

const ORDER: MinNotionalScope = MinNotionalScope::Order;
const FILL: MinNotionalScope = MinNotionalScope::Fill;

/// Flat hourly bars from 2025-01-01 00:00 UTC, each `(price, volume)`.
fn tape(bars: &[(f64, f64)]) -> PriceSeries {
    PriceSeries {
        symbol: "TEST".into(),
        bars: bars
            .iter()
            .enumerate()
            .map(|(hour, &(price, volume))| Bar {
                timestamp: Utc
                    .with_ymd_and_hms(2025, 1, 1, u32::try_from(hour).unwrap(), 0, 0)
                    .unwrap(),
                open: price,
                high: price,
                low: price,
                close: price,
                volume,
            })
            .collect(),
    }
}

struct Scoped {
    scope: MinNotionalScope,
    remainder: Remainder,
    participation: f64,
    capital: f64,
    fee: f64,
    budget: BuyBudget,
}

impl Scoped {
    fn new(scope: MinNotionalScope, minimum: f64) -> Self {
        Self {
            scope,
            remainder: CARRY,
            participation: 1.0,
            capital: 10_000.0,
            fee: 0.0,
            budget: BuyBudget {
                min_notional: Some(minimum),
                ..BuyBudget::default()
            },
        }
    }

    fn run(&self, series: &PriceSeries, signals: Vec<Signal>) -> (Vec<OrderEvent>, BacktestResult) {
        let config = BacktestConfig {
            initial_capital: self.capital,
            execution: ExecutionPolicy::VolumeCapped {
                version: 1,
                participation: self.participation,
                remainder: self.remainder,
                min_notional_scope: self.scope,
            },
            slippage: 0.0,
            trading_fee: self.fee,
            ..Default::default()
        };
        let run = StrategyRun::benchmark("Scripted", Box::new(Scripted(signals)));
        let mut ledger = Vec::new();
        let result = Backtester::new(config)
            .run_with_runtime(
                series,
                run,
                &self.budget,
                0,
                |event| {
                    ledger.push(event);
                    Ok(())
                },
                |_| {},
            )
            .unwrap();
        reconcile(series, &result, &ledger);
        if self.scope == FILL {
            let minimum = self.budget.min_notional.unwrap_or_default();
            for fill in ledger.iter().filter(|o| o.quantity > 0.0) {
                assert!(fill.quantity * fill.price >= minimum - 1e-9, "{fill:?}");
            }
        }
        (ledger, result)
    }
}

#[test]
fn issue_265_reproduction_under_both_scopes() {
    // 00:00 (99,100,99,100), 01:00 at 100 and 02:00 at 200, volume 0.1 everywhere.
    let mut series = tape(&[(100.0, 0.1), (100.0, 0.1), (200.0, 0.1)]);
    series.bars[0].open = 99.0;
    series.bars[0].low = 99.0;
    let signals = vec![Signal::Buy { amount: 100.0 }];
    let mut order = Scoped::new(ORDER, 25.0);
    order.capital = 100.0;
    let (ledger, result) = order.run(&series, signals.clone());
    // Legacy contract: the 100 order meets the minimum, so fills worth 10 and 20 execute.
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 100.0, 0.1, 90.0),
            (0, 2, "buy", "partial", 200.0, 0.1, 70.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(2));
    let fill = Scoped {
        scope: FILL,
        ..order
    };
    let (ledger, result) = fill.run(&series, signals);
    // Per-fill contract: neither open offers 25 of liquidity, so nothing executes.
    assert_rows(&ledger, &[]);
    assert_eq!(result.executed_orders, Some(0));
    assert_eq!(result.below_minimum_buys, 0);
}

#[test]
fn per_fill_minimum_defers_a_small_first_fill_to_the_carried_order() {
    let series = tape(&[(10.0, 1.0), (10.0, 3.0), (10.0, 10.0), (10.0, 10.0)]);
    let (ledger, _) = Scoped::new(ORDER, 25.0).run(&series, vec![BUY]);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 10.0, 1.0, 9990.0),
            (0, 2, "buy", "partial", 10.0, 3.0, 9960.0),
            (0, 3, "buy", "filled", 10.0, 6.0, 9900.0),
        ],
    );
    let (ledger, _) = Scoped::new(FILL, 25.0).run(&series, vec![BUY]);
    assert_rows(
        &ledger,
        &[
            (0, 2, "buy", "partial", 10.0, 3.0, 9970.0),
            (0, 3, "buy", "filled", 10.0, 7.0, 9900.0),
        ],
    );
    let mut cancel = Scoped::new(FILL, 25.0);
    cancel.remainder = Remainder::Cancel;
    let (ledger, _) = cancel.run(&series, vec![BUY]);
    assert_rows(&ledger, &[(0, 1, "buy", "expired", 10.0, 0.0, 10_000.0)]);
}

#[test]
fn per_fill_minimum_expires_a_carried_fill_that_never_reaches_it() {
    let series = tape(&[(10.0, 1.0), (10.0, 1.0), (10.0, 1.0), (10.0, 1.0)]);
    let (ledger, result) = Scoped::new(FILL, 25.0).run(&series, vec![BUY]);
    assert_rows(&ledger, &[(0, 3, "buy", "expired", 10.0, 0.0, 10_000.0)]);
    assert_eq!(result.executed_orders, Some(0));
}

#[test]
fn per_fill_minimum_expires_a_buy_remainder_below_it_at_once() {
    let series = tape(&[(10.0, 8.0), (10.0, 100.0), (10.0, 100.0), (10.0, 100.0)]);
    let (ledger, result) = Scoped::new(ORDER, 25.0).run(&series, vec![BUY]);
    // Legacy contract: the 20 remainder is re-checked as an order at each open.
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 10.0, 8.0, 9920.0),
            (0, 2, "buy", "below_min_notional", 10.0, 0.0, 9920.0),
            (0, 3, "buy", "below_min_notional", 10.0, 0.0, 9920.0),
            (0, 3, "buy", "expired", 10.0, 0.0, 9920.0),
        ],
    );
    assert_eq!(result.below_minimum_buys, 2);
    let (ledger, result) = Scoped::new(FILL, 25.0).run(&series, vec![BUY]);
    // A fixed 20 notional can never yield a 25 fill, so it expires where it was left.
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 10.0, 8.0, 9920.0),
            (0, 1, "buy", "expired", 10.0, 0.0, 9920.0),
        ],
    );
    assert_eq!(result.below_minimum_buys, 0);
}

#[test]
fn per_fill_minimum_carries_a_buy_remainder_worth_exactly_the_minimum() {
    // A 51 buy at 26 into one unit of liquidity fills 26 and leaves exactly 25. Scaling the
    // order by its unfilled fraction gives 24.999999999999996, which must not be expired
    // or rejected against a minimum of 25.
    let signals = vec![Signal::Buy { amount: 51.0 }];
    let (amount, price) = (
        std::hint::black_box(51.0_f64),
        std::hint::black_box(26.0_f64),
    );
    assert!(amount * (1.0 - 1.0 / (amount / price)) < 25.0);
    let series = tape(&[(26.0, 1.0), (26.0, 100.0), (26.0, 100.0), (26.0, 100.0)]);
    let (ledger, result) = Scoped::new(FILL, 25.0).run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 26.0, 1.0, 9974.0),
            (0, 2, "buy", "filled", 26.0, 25.0 / 26.0, 9949.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(2));
    assert_eq!(result.below_minimum_buys, 0);
    // Under cancel the eligible remainder still expires where it was left.
    let mut cancel = Scoped::new(FILL, 25.0);
    cancel.remainder = Remainder::Cancel;
    let (ledger, _) = cancel.run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 26.0, 1.0, 9974.0),
            (0, 1, "buy", "expired", 26.0, 0.0, 9974.0),
        ],
    );
    // The legacy order scope keeps its arithmetic: the remainder prices a hair below 25
    // and is re-checked as an order at each open.
    let (ledger, result) = Scoped::new(ORDER, 25.0).run(&series, signals);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "partial", 26.0, 1.0, 9974.0),
            (0, 2, "buy", "below_min_notional", 26.0, 0.0, 9974.0),
            (0, 3, "buy", "below_min_notional", 26.0, 0.0, 9974.0),
            (0, 3, "buy", "expired", 26.0, 0.0, 9974.0),
        ],
    );
    assert_eq!(result.below_minimum_buys, 2);
}

#[test]
fn per_fill_minimum_applies_to_carried_sells_at_their_execution_price() {
    // Buy 10 units, then sell them into 1, 2 and 10 units of liquidity; the price rises
    // to 15 at 03:00, so the carried sell's 2-unit fill is worth 30 there.
    let series = tape(&[
        (10.0, 100.0),
        (10.0, 1.0),
        (10.0, 2.0),
        (15.0, 10.0),
        (10.0, 10.0),
    ]);
    let signals = vec![BUY, SELL];
    let (ledger, _) = Scoped::new(ORDER, 25.0).run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 2, "sell", "partial", 10.0, 1.0, 9910.0),
            (1, 3, "sell", "partial", 15.0, 2.0, 9940.0),
            (1, 4, "sell", "filled", 10.0, 7.0, 10_010.0),
        ],
    );
    let (ledger, _) = Scoped::new(FILL, 25.0).run(&series, signals);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 3, "sell", "partial", 15.0, 2.0, 9930.0),
            (1, 4, "sell", "filled", 10.0, 8.0, 10_010.0),
        ],
    );
    // At 10 the 2-unit fill is worth only 20, so it waits for the 10-unit open.
    let mut flat = series.clone();
    let bar = &mut flat.bars[3];
    (bar.open, bar.high, bar.low, bar.close) = (10.0, 10.0, 10.0, 10.0);
    let (ledger, _) = Scoped::new(FILL, 25.0).run(&flat, vec![BUY, SELL]);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 4, "sell", "filled", 10.0, 10.0, 10_000.0),
        ],
    );
}

#[test]
fn per_fill_minimum_blocks_a_small_partial_fill_of_a_fresh_sell_and_carries_it_whole() {
    // Buy 10 units at 10, then sell the whole position (worth 100, so the order meets the
    // minimum) into 1, 1 and 10 units of liquidity.
    let series = tape(&[
        (10.0, 100.0),
        (10.0, 1.0),
        (10.0, 1.0),
        (10.0, 10.0),
        (10.0, 10.0),
    ]);
    let signals = vec![BUY, SELL];
    let (ledger, _) = Scoped::new(ORDER, 25.0).run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 2, "sell", "partial", 10.0, 1.0, 9910.0),
            (1, 3, "sell", "partial", 10.0, 1.0, 9920.0),
            (1, 4, "sell", "filled", 10.0, 8.0, 10_000.0),
        ],
    );
    // The fresh sell's 1-unit fill is worth 10, so nothing executes and the whole position
    // carries to the open that can take it in one fill.
    let (ledger, result) = Scoped::new(FILL, 25.0).run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 4, "sell", "filled", 10.0, 10.0, 10_000.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(2));
    // Under cancel the blocked fresh sell expires at its first open with the position intact.
    let mut cancel = Scoped::new(FILL, 25.0);
    cancel.remainder = Remainder::Cancel;
    let (ledger, result) = cancel.run(&series, signals.clone());
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 2, "sell", "expired", 10.0, 0.0, 9900.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(1));
    // When the carry runs out before liquidity returns, the whole order expires unfilled.
    let mut thin = series.clone();
    thin.bars[3].volume = 1.0;
    let (ledger, result) = Scoped::new(FILL, 25.0).run(&thin, signals);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 10.0, 10.0, 9900.0),
            (1, 4, "sell", "expired", 10.0, 0.0, 9900.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(1));
}

#[test]
fn per_fill_minimum_tolerates_rounding_in_a_carried_sell_worth_exactly_the_minimum() {
    // 100/9 units bought at 9; selling 10 of them leaves 100/9 - 10, which prices at
    // 9.999999999999996 rather than 10 and must still clear a minimum of 10.
    let remainder = 100.0 / 9.0 - 10.0;
    assert!(remainder * 9.0 < 10.0);
    let series = tape(&[(9.0, 1000.0), (9.0, 10.0), (9.0, 1000.0), (9.0, 1000.0)]);
    let (ledger, result) = Scoped::new(FILL, 10.0).run(&series, vec![BUY, SELL]);
    assert_rows(
        &ledger,
        &[
            (0, 1, "buy", "filled", 9.0, 100.0 / 9.0, 9900.0),
            (1, 2, "sell", "partial", 9.0, 10.0, 9990.0),
            (1, 3, "sell", "filled", 9.0, remainder, 10_000.0),
        ],
    );
    assert_eq!(result.executed_orders, Some(3));
}

#[test]
fn blocked_fill_leaves_the_daily_allowance_for_the_carried_order() {
    let series = tape(&[(10.0, 1.0), (10.0, 10.0), (10.0, 10.0), (10.0, 10.0)]);
    for (scope, expected) in [
        (
            ORDER,
            &[
                (0, 1, "buy", "partial", 10.0, 1.0, 9990.0),
                (0, 2, "buy", "filled", 10.0, 3.0, 9960.0),
            ][..],
        ),
        (FILL, &[(0, 2, "buy", "filled", 10.0, 4.0, 9960.0)][..]),
    ] {
        let mut scoped = Scoped::new(scope, 25.0);
        scoped.budget.daily_limit = Some(40.0);
        // The later same-side signal is ignored while the carry is pending, and the day's
        // allowance is spent by the time it could trade.
        let (ledger, _) = scoped.run(&series, vec![BUY, BUY, BUY]);
        let mut rows = expected.to_vec();
        rows.push((2, 3, "buy", "daily_limit", 10.0, 0.0, 9960.0));
        assert_rows(&ledger, &rows);
    }
}

#[test]
fn per_fill_minimum_is_measured_before_fees() {
    // 2.48 units at 10 are worth 24.80 before and 25.048 after a 1% fee.
    let series = tape(&[(10.0, 2.48), (10.0, 100.0), (10.0, 100.0)]);
    for include_fees in [false, true] {
        let mut order = Scoped::new(ORDER, 25.0);
        order.fee = 0.01;
        order.budget.include_fees = include_fees;
        let (ledger, _) = order.run(&series, vec![BUY]);
        assert_rows(
            &ledger,
            &[
                (0, 1, "buy", "partial", 10.0, 2.48, 9974.952),
                (0, 2, "buy", "filled", 10.0, 7.52, 9899.0),
            ],
        );
        near(ledger[0].fee, 0.248);
        near(ledger[1].fee, 0.752);
        let fill = Scoped {
            scope: FILL,
            ..order
        };
        let (ledger, _) = fill.run(&series, vec![BUY]);
        assert_rows(&ledger, &[(0, 2, "buy", "filled", 10.0, 10.0, 9899.0)]);
        near(ledger[0].fee, 1.0);
    }
}

#[test]
fn min_notional_scope_defaults_to_order_and_round_trips() {
    let legacy = r#"{"model":"volume_capped","version":1,"participation":0.5,"remainder":{"policy":"cancel"}}"#;
    let policy: ExecutionPolicy = serde_json::from_str(legacy).unwrap();
    assert!(matches!(
        policy,
        ExecutionPolicy::VolumeCapped {
            min_notional_scope: MinNotionalScope::Order,
            ..
        }
    ));
    // The legacy scope is not written, so manifests saved before it existed are unchanged.
    assert_eq!(serde_json::to_string(&policy).unwrap(), legacy);
    let fill = r#"{"model":"volume_capped","version":1,"participation":0.5,"remainder":{"policy":"cancel"},"min_notional_scope":"fill"}"#;
    let policy: ExecutionPolicy = serde_json::from_str(fill).unwrap();
    assert!(matches!(
        policy,
        ExecutionPolicy::VolumeCapped {
            min_notional_scope: MinNotionalScope::Fill,
            ..
        }
    ));
    assert_eq!(serde_json::to_string(&policy).unwrap(), fill);
    let invalid = r#"{"model":"volume_capped","version":1,"participation":0.5,"remainder":{"policy":"cancel"},"min_notional_scope":"leg"}"#;
    assert!(serde_json::from_str::<ExecutionPolicy>(invalid).is_err());
}

#[test]
fn fifo_v2_keeps_and_sells_a_remainder_smaller_than_legacy_lot_epsilon() {
    let mut series = fixture();
    let price = 2_f64.powi(32);
    for bar in &mut series.bars {
        bar.open = price;
        bar.high = price;
        bar.low = price;
        bar.close = price;
        bar.volume = 1.0;
    }
    let signals = vec![
        Signal::Buy { amount: 8.0 },
        Signal::Sell { amount: 6.0 },
        SELL,
    ];
    for (policy, expected_cash, expected_rows) in [
        (ExecutionPolicy::NextOpen, 9998.0, 2),
        (ExecutionPolicy::NextOpenV2, 10000.0, 3),
        (
            ExecutionPolicy::VolumeCapped {
                version: 3,
                participation: 1.0,
                remainder: CARRY,
                min_notional_scope: MinNotionalScope::Order,
            },
            10000.0,
            3,
        ),
    ] {
        let config = BacktestConfig {
            execution: policy,
            slippage: 0.0,
            trading_fee: 0.0,
            ..Default::default()
        };
        let mut orders = Vec::new();
        let result = Backtester::new(config)
            .run_with_runtime(
                &series,
                StrategyRun::benchmark("Scripted", Box::new(Scripted(signals.clone()))),
                &BuyBudget::default(),
                0,
                |event| {
                    orders.push(event);
                    Ok(())
                },
                |_| {},
            )
            .unwrap();
        assert_eq!(orders.len(), expected_rows);
        assert_eq!(orders.last().unwrap().cash, expected_cash);
        assert_eq!(result.final_value, expected_cash);
        if expected_rows == 3 {
            assert_eq!(orders[2].quantity, 2.0 / price);
            assert_eq!(result.trade_log[1].quantity, orders[2].quantity);
            assert_eq!(result.trade_log[1].pnl, Some(0.0));
            reconcile(&series, &result, &orders);
        }
    }
}
