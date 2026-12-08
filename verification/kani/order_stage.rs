// Compile the actual engine helper without pulling in the full workspace.
// No implementation is copied into the verifier harness.
#[path = "../../crates/qbt-engine/src/backtest/execution/models/carry_policy.rs"]
mod carry_policy;

use carry_policy::{CarryAction as A, Side, carry_action};

#[kani::proof]
fn carried_order_uses_expected_pass() {
    // All three values are generated without assumptions or filters. The
    // bool chooses both versions; it cannot represent an unsupported one.
    let v2: bool = kani::any();
    let pending = side(kani::any(), kani::any());
    let fresh = side(kani::any(), kani::any());
    let version = if v2 { 2 } else { 1 };
    let expected = match pending {
        None => A::RunNow,
        Some(Side::Buy) => match (v2, fresh) {
            (true, Some(Side::Sell)) => A::CancelBeforeFill,
            _ => A::DeferToBuyPass,
        },
        Some(Side::Sell) => match (v2, fresh) {
            (true, Some(Side::Buy)) => A::CancelBeforeFill,
            _ => A::RunNow,
        },
    };
    assert_eq!(
        carry_action(version, pending, fresh),
        expected,
        "carried-order stage violates the execution policy"
    );
    kani::cover!(v2 && pending == Some(Side::Buy) && fresh == Some(Side::Sell));
    kani::cover!(!v2 && pending == Some(Side::Buy) && fresh == Some(Side::Sell));
    kani::cover!(v2 && pending == Some(Side::Sell) && fresh == Some(Side::Buy));
    kani::cover!(pending.is_none() && fresh.is_none());
}

fn side(present: bool, is_buy: bool) -> Option<Side> {
    if !present {
        None
    } else if is_buy {
        Some(Side::Buy)
    } else {
        Some(Side::Sell)
    }
}
