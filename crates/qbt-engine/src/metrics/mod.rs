use serde::{Deserialize, Serialize};

/// Risk-adjusted performance metrics
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PerformanceMetrics {
    pub total_return: f64,
    pub cagr: f64,
    pub sharpe_ratio: Option<f64>,
    pub sortino_ratio: Option<f64>,
    pub calmar_ratio: Option<f64>,
    pub max_drawdown: f64,
    pub ulcer_index: f64,
    pub volatility: f64, // annualized
    pub downside_risk: f64,
    pub win_rate: Option<f64>,
    pub profit_factor: Option<ProfitFactor>,
    pub num_trades: usize,
    pub avg_trade_pnl: f64,
    pub avg_win: f64,
    pub avg_loss: f64,
    pub best_trade: f64,
    pub worst_trade: f64,
}

/// A profit factor needs realized losses to have a finite value.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub enum ProfitFactor {
    /// There are realized gains and zero realized losses.
    #[serde(rename = "infinite")]
    Infinite,
    #[serde(untagged)]
    Finite(f64),
}

impl PerformanceMetrics {
    pub fn calculate(
        equity: &[f64],
        returns: &[f64],
        risk_free_rate: f64,
        bars_per_year: f64,
        trade_pnls: &[f64],
    ) -> Self {
        let (total_return, cagr) = equity_return(equity, bars_per_year);

        // Volatility
        let mean_ret = returns.iter().sum::<f64>() / returns.len().max(1) as f64;
        let variance = returns.iter().map(|r| (r - mean_ret).powi(2)).sum::<f64>()
            / returns.len().saturating_sub(1).max(1) as f64;
        let volatility = variance.sqrt() * (bars_per_year).sqrt();

        let annual_excess_return = mean_ret * bars_per_year - risk_free_rate;
        let sharpe_ratio = finite_ratio(annual_excess_return, volatility);

        // Downside risk
        let downside_dev: Vec<f64> = returns
            .iter()
            .filter_map(|r| if *r < 0.0 { Some((-r).powi(2)) } else { None })
            .collect();
        let downside_var = if downside_dev.is_empty() {
            0.0
        } else {
            downside_dev.iter().sum::<f64>() / returns.len() as f64
        };
        let downside_risk = downside_var.sqrt() * (bars_per_year).sqrt();

        let sortino_ratio = finite_ratio(annual_excess_return, downside_risk);

        // Max drawdown
        let mut peak = equity.first().copied().unwrap_or(0.0);
        let mut max_dd = 0.0;
        for &val in equity.iter() {
            if val > peak {
                peak = val;
            }
            let dd = (peak - val) / peak;
            if dd > max_dd {
                max_dd = dd;
            }
        }

        let calmar_ratio = finite_ratio(cagr, max_dd);

        // Ulcer index
        let dd_values: Vec<f64> = {
            let mut peak = equity.first().copied().unwrap_or(0.0);
            equity
                .iter()
                .map(|&val| {
                    if val > peak {
                        peak = val;
                    }
                    (peak - val) / peak
                })
                .collect()
        };
        let mean_square_drawdown =
            dd_values.iter().map(|d| d * d).sum::<f64>() / dd_values.len().max(1) as f64;
        let ulcer_index = mean_square_drawdown.sqrt() * 100.0;

        // Trade stats
        let wins: Vec<f64> = trade_pnls.iter().filter(|p| **p > 0.0).copied().collect();
        let losses: Vec<f64> = trade_pnls.iter().filter(|p| **p < 0.0).copied().collect();
        let win_rate = finite_ratio(wins.len() as f64, trade_pnls.len() as f64);
        let gross_profit = wins.iter().fold(0.0, |sum, pnl| sum + pnl);
        let gross_loss: f64 = losses.iter().map(|p| -p).sum();
        let profit_factor = if gross_loss == 0.0 && gross_profit > 0.0 {
            Some(ProfitFactor::Infinite)
        } else {
            finite_ratio(gross_profit, gross_loss).map(ProfitFactor::Finite)
        };
        let avg_trade_pnl = if !trade_pnls.is_empty() {
            trade_pnls.iter().sum::<f64>() / trade_pnls.len() as f64
        } else {
            0.0
        };
        let avg_win = if !wins.is_empty() {
            gross_profit / wins.len() as f64
        } else {
            0.0
        };
        let avg_loss = if !losses.is_empty() {
            gross_loss / losses.len() as f64
        } else {
            0.0
        };
        let best_trade = wins.iter().copied().max_by(f64::total_cmp).unwrap_or(0.0);
        let worst_trade = losses.iter().copied().min_by(f64::total_cmp).unwrap_or(0.0);

        Self {
            total_return,
            cagr,
            sharpe_ratio,
            sortino_ratio,
            calmar_ratio,
            max_drawdown: max_dd,
            ulcer_index,
            volatility,
            downside_risk,
            win_rate,
            profit_factor,
            num_trades: trade_pnls.len(),
            avg_trade_pnl,
            avg_win,
            avg_loss,
            best_trade,
            worst_trade,
        }
    }
}

pub(crate) fn equity_return(equity: &[f64], bars_per_year: f64) -> (f64, f64) {
    let total_return = equity
        .last()
        .map(|e| e / equity.first().unwrap_or(&1.0) - 1.0)
        .unwrap_or(0.0);
    let years = equity.len().saturating_sub(1) as f64 / bars_per_year;
    let cagr = if years > 0.0 && equity.first().map(|e| *e > 0.0).unwrap_or(false) {
        (equity.last().unwrap() / equity.first().unwrap()).powf(1.0 / years) - 1.0
    } else {
        0.0
    };
    (total_return, cagr)
}

pub(crate) fn xirr(flows: &[(f64, f64)]) -> Option<f64> {
    if flows
        .iter()
        .any(|(year, amount)| !year.is_finite() || !amount.is_finite())
    {
        return None;
    }
    let nonzero = flows.iter().filter(|(_, amount)| *amount != 0.0);
    let first_year = nonzero.clone().next()?.0;
    let last_year = nonzero.clone().next_back()?.0;
    let signs = nonzero.clone().map(|(_, amount)| amount.is_sign_positive());
    let sign_changes = signs
        .clone()
        .zip(signs.skip(1))
        .filter(|(left, right)| left != right)
        .count();
    if first_year == last_year || sign_changes != 1 {
        return None;
    }
    let scale = nonzero
        .clone()
        .map(|(_, amount)| amount.abs())
        .fold(0.0, f64::max);
    let npv = |rate: f64| {
        let discount = rate.ln_1p();
        // Scale all terms by the same positive factor to avoid overflow at the endpoints.
        let anchor = if discount < 0.0 {
            last_year
        } else {
            first_year
        };
        nonzero
            .clone()
            .map(|(years, amount)| amount / scale * ((anchor - years) * discount).exp())
            .sum::<f64>()
    };
    let (mut low, mut high) = (-0.999_999, 1_000_000.0);
    let at_low = npv(low);
    let at_high = npv(high);
    if at_low == 0.0 {
        return Some(low);
    }
    if at_high == 0.0 {
        return Some(high);
    }
    if at_low.is_sign_positive() == at_high.is_sign_positive() {
        return None;
    }
    for _ in 0..200 {
        let middle = (low + high) / 2.0;
        let value = npv(middle);
        if value == 0.0 || high - low < 1e-12 {
            return Some(middle);
        }
        if value.is_sign_positive() == at_low.is_sign_positive() {
            low = middle;
        } else {
            high = middle;
        }
    }
    Some((low + high) / 2.0)
}

pub(crate) fn finite_ratio(numerator: f64, denominator: f64) -> Option<f64> {
    if denominator <= 0.0 || !denominator.is_finite() {
        return None;
    }
    let ratio = numerator / denominator;
    ratio.is_finite().then_some(ratio)
}

pub(crate) fn format_ratio(ratio: Option<f64>) -> String {
    ratio.map_or_else(|| "N/A".into(), |value| format!("{value:.2}"))
}

pub(crate) fn format_win_rate(rate: Option<f64>, num_trades: usize) -> String {
    if num_trades == 0 {
        return "N/A (no closed trades)".into();
    }
    rate.map_or_else(|| "N/A".into(), |value| format!("{:.1}%", value * 100.0))
}

pub(crate) fn format_profit_factor(factor: Option<ProfitFactor>, num_trades: usize) -> String {
    if num_trades == 0 {
        return "N/A (no closed trades)".into();
    }
    match factor {
        Some(ProfitFactor::Infinite) => "∞ (no realized losses)".into(),
        Some(ProfitFactor::Finite(value)) => format_ratio(Some(value)),
        None => "N/A".into(),
    }
}

impl std::fmt::Display for PerformanceMetrics {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        writeln!(f, "=== Performance Metrics ===")?;
        writeln!(f, "Total Return: {:.2}%", self.total_return * 100.0)?;
        writeln!(f, "CAGR: {:.2}%", self.cagr * 100.0)?;
        writeln!(f, "Sharpe Ratio: {}", format_ratio(self.sharpe_ratio))?;
        writeln!(f, "Sortino Ratio: {}", format_ratio(self.sortino_ratio))?;
        writeln!(f, "Calmar Ratio: {}", format_ratio(self.calmar_ratio))?;
        writeln!(f, "Max Drawdown: {:.2}%", self.max_drawdown * 100.0)?;
        writeln!(f, "Ulcer Index: {:.2}", self.ulcer_index)?;
        writeln!(f, "Volatility: {:.2}%", self.volatility * 100.0)?;
        writeln!(
            f,
            "Win Rate: {}",
            format_win_rate(self.win_rate, self.num_trades)
        )?;
        writeln!(
            f,
            "Profit Factor: {}",
            format_profit_factor(self.profit_factor, self.num_trades)
        )?;
        writeln!(f, "Trades: {}", self.num_trades)?;
        writeln!(f, "Avg Trade PnL: {:.2}", self.avg_trade_pnl)?;
        writeln!(f, "Best Trade: {:.2}", self.best_trade)?;
        writeln!(f, "Worst Trade: {:.2}", self.worst_trade)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xirr_handles_defined_and_undefined_cash_flows() {
        assert_eq!(xirr(&[(0.0, -1000.0), (0.5, -500.0), (1.0, 0.0)]), None);
        assert_eq!(xirr(&[(0.0, -1000.0), (0.5, 3000.0), (1.0, -2500.0)]), None);
        assert_eq!(xirr(&[(0.0, -1000.0), (1.0, 0.0001)]), None);
        assert!((xirr(&[(0.0, -1000.0), (1.0, 1100.0)]).unwrap() - 0.1).abs() < 1e-9);
    }

    #[test]
    fn test_calculate() {
        let equity = vec![10000.0, 10100.0, 9900.0, 10200.0, 10500.0];
        let returns: Vec<f64> = equity.windows(2).map(|w| (w[1] - w[0]) / w[0]).collect();
        let trade_pnls = vec![100.0, -50.0, 200.0];

        let metrics = PerformanceMetrics::calculate(&equity, &returns, 0.03, 8760.0, &trade_pnls);

        assert!(metrics.total_return > 0.0);
        assert!(metrics.max_drawdown > 0.0);
        assert!(metrics.num_trades == 3);
        assert_eq!(metrics.win_rate, Some(2.0 / 3.0));
        assert_eq!(metrics.profit_factor, Some(ProfitFactor::Finite(6.0)));
    }

    #[test]
    fn a_break_even_closed_trade_has_zero_win_rate_and_an_undefined_profit_factor() {
        let metrics = PerformanceMetrics::calculate(&[100.0, 100.0], &[0.0], 0.03, 8760.0, &[0.0]);

        assert_eq!(metrics.num_trades, 1);
        assert_eq!(metrics.win_rate, Some(0.0));
        assert_eq!(metrics.profit_factor, None);
        assert_eq!(metrics.volatility, 0.0);
    }
}
