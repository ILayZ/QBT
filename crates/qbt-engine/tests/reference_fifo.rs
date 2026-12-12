use qbt_engine::backtest::{BacktestConfig, Backtester, ExecutionPolicy, Trade};
use qbt_engine::data::{Bar, PriceSeries};
use qbt_engine::strategy::{Strategy, dsl::RuleDocument};
use serde::Deserialize;

#[derive(Deserialize)]
struct Fixture {
    rule: RuleDocument,
    execution: ExecutionPolicy,
    bars: Vec<Bar>,
    trades: Vec<Trade>,
}

#[test]
fn volume_capped_fifo_trade_log_matches_hand_calculated_lots() {
    const DATA: &str = include_str!("../../../verification/reference/fifo_v3.json");
    let fixture: Fixture = serde_json::from_str(DATA).unwrap();
    let engine = Backtester::new(BacktestConfig {
        initial_capital: 256.0,
        trading_fee: 0.125,
        slippage: 0.0,
        execution: fixture.execution,
        ..Default::default()
    });
    let series = PriceSeries {
        symbol: "FIFO".into(),
        bars: fixture.bars,
    };
    let result = engine.run(&series, &Strategy::Rule(fixture.rule)).unwrap();
    // These hand-computed lot prices, fees and quantities are exactly representable.
    assert_eq!(
        serde_json::to_value(result.trade_log).unwrap(),
        serde_json::to_value(fixture.trades).unwrap()
    );
}
