//! Discrete policy for staging a carried order around the open's sell pass.

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Side {
    Buy,
    Sell,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum CarryAction {
    RunNow,
    DeferToBuyPass,
    CancelBeforeFill,
}

/// Select the carried-order disposition before any pricing or execution.
pub(super) fn carry_action(
    version: u32,
    pending: Option<Side>,
    fresh: Option<Side>,
) -> CarryAction {
    match (pending, fresh) {
        (Some(carried), Some(next)) if version == 2 && carried != next => {
            CarryAction::CancelBeforeFill
        }
        (Some(Side::Buy), _) => CarryAction::DeferToBuyPass,
        _ => CarryAction::RunNow,
    }
}
