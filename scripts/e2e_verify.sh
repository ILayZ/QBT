#!/usr/bin/env bash
# QBT end-to-end verification harness
# Runs the release binary against sample data and asserts tangible outputs.
# Usage: ./scripts/e2e_verify.sh [path-to-binary]
set -uo pipefail

PYTHON=${PYTHON:-python3}
default_bin="target/release/qbt"
if [[ ${OS:-} == Windows_NT ]]; then default_bin+=".exe"; fi
BIN="${1:-$default_bin}"
DATA="data/sample_btc_1h.csv"
OUT_DIR=".e2e"
mkdir -p "$OUT_DIR"

pass=0; fail=0
ok()   { echo "  [PASS] $1"; pass=$((pass+1)); }
bad()  { echo "  [FAIL] $1"; fail=$((fail+1)); }

echo "== QBT E2E =="

# 0. Binary exists and is executable
if [[ -x "$BIN" ]]; then ok "binary present: $BIN"; else bad "binary missing: $BIN (build not finished?)"; fi
[[ -f "$DATA" ]] && ok "sample data present ($(wc -l < "$DATA") lines)" || bad "sample data missing"

# 1. strategies
if [[ -x "$BIN" ]]; then
  if "$BIN" strategies --verbose > "$OUT_DIR/strategies.txt" 2>"$OUT_DIR/strategies.err"; then
    ok "strategies --verbose exit 0"
    grep -qiE "DCA|Momentum|Vol" "$OUT_DIR/strategies.txt" && ok "strategies listed" || bad "no known strategies in output"
  else
    bad "strategies --verbose failed (see .e2e/strategies.err)"
  fi
fi

if "$PYTHON" scripts/check_bar_rule.py "$BIN"; then
  ok "versioned bar rule execution, validation and replay"
else
  bad "versioned bar rule execution, validation and replay"
fi

# 2. run (DCA) -> HTML report
if [[ -x "$BIN" ]]; then
  if "$BIN" run --input "$DATA" --strategy DCA --dca-interval 24 --dca-amount 100 \
      --capital 10000 --fee 0.001 --output "$OUT_DIR/report.html" > "$OUT_DIR/run.txt" 2>"$OUT_DIR/run.err"; then
    ok "run DCA exit 0"
    if [[ -s "$OUT_DIR/report.html" ]] && grep -qiE "<html|<!DOCTYPE|svg" "$OUT_DIR/report.html"; then
      ok "HTML report produced (bytes: $(wc -c < "$OUT_DIR/report.html"))"
    else
      bad "report.html missing/empty/non-HTML"
    fi
    grep -qiE "return|sharpe|drawdown|win" "$OUT_DIR/run.txt" && ok "metrics present in stdout" || echo "  [note] no metric keywords in stdout"
  else
    bad "run DCA failed (see .e2e/run.err)"
  fi
fi

# 3. walk-forward (MomentumSMA)
# NOTE: walk_forward requires train_bars+test_bars <= total_bars, where each "month"
#   = 30 days * 24 hourly bars = 720 bars. Sample data = 4320 bars (~180 days).
#   train=1/test=1/step=1 month => 720/720/720 bars => loop yields 5 OOS periods.
#   Do NOT use train=12/test=6 (8640+4320=12960 bars) here — it exceeds 4320 and
#   walk_forward bails with "Insufficient data for walk-forward with current window sizes".
if [[ -x "$BIN" ]]; then
  if "$BIN" walk-forward --input "$DATA" --strategy MomentumSMA --train 1 --test 1 --step 1 \
      --output "$OUT_DIR/walk.html" > "$OUT_DIR/walk.txt" 2>"$OUT_DIR/walk.err"; then
    ok "walk-forward exit 0"
    [[ -s "$OUT_DIR/walk.html" ]] && ok "walk-forward HTML produced" || bad "walk.html missing/empty"
  else
    bad "walk-forward failed (see .e2e/walk.err)"
  fi
fi

# One $100 buy at the second open ($50), $1 fee, final close $55:
# $899 in cash + 2 units * $55 = $1009.
if [[ -x "$BIN" ]]; then
  cat > "$OUT_DIR/reference.csv" <<'CSV'
timestamp,open,high,low,close,volume
2024-01-01T00:00:00Z,40.0,40.0,40.0,40.0,1.0
2024-01-01T01:00:00Z,50.0,55.0,50.0,55.0,1.0
CSV
  if "$BIN" run --input "$OUT_DIR/reference.csv" --strategy DCA --dca-interval 1 \
      --capital 1000 --dca-amount 100 --fee 0.01 --slippage 0 --output "$OUT_DIR/reference.html" &&
      grep -Fq 'Final Value</b></td><td>1009.00 units</td>' "$OUT_DIR/reference.html"; then
    ok "reference DCA final value"
  else
    bad "reference DCA final value"
  fi
fi

for mode in exclusive inclusive; do
  flags=()
  [[ "$mode" == inclusive ]] && flags+=(--limit-includes-fees)
  if "$BIN" run --input "$DATA" --strategy all --capital 1800 --order-amount 10 \
      --daily-limit 10 "${flags[@]}" --ledger "$OUT_DIR/orders.csv" --output "$OUT_DIR/all.html" &&
      "$PYTHON" scripts/check_budget.py "$DATA" "$OUT_DIR/orders.csv" "$OUT_DIR/all.html" "$mode"; then
    ok "daily limit and portfolio reconciliation ($mode)"
  else
    bad "daily limit and portfolio reconciliation ($mode)"
  fi
done

if "$BIN" run --input "$DATA" --strategy all --capital 1800 --order-amount 10 \
    --daily-limit 10 --min-notional 1 --quote-currency USD --output "$OUT_DIR/min.html" --ledger "$OUT_DIR/min.csv" &&
    "$PYTHON" - "$OUT_DIR/min.html" "$OUT_DIR/min.csv" <<'PYTHON'
import csv
import hashlib
import re
import sys
from pathlib import Path

html = Path(sys.argv[1]).read_text()
with open(sys.argv[2]) as stream:
    orders = list(csv.DictReader(stream))
# Baseline from the pre-workspace master build b4d9065, using the same sample and flags.
expected_final = {
    "DCA": "1875.49 USD", "DipDCA": "1862.67 USD", "VolAdjustedDCA": "1800.00 USD",
    "MomentumSMA": "1796.51 USD", "RegimeSwitch": "1799.83 USD",
    "Cash": "1800.00 USD", "Buy and hold": "1810.05 USD",
}
ledger_hash = hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest()
assert ledger_hash == "4ed35aa10ab70b75d1b613e60b23a9a94b87a86077ca152c983e3cd7492ab6bf", ledger_hash
assert "<svg" in html
assert html.count("no fills: every buy was below min_notional") == 1
for name in ("DCA", "DipDCA", "VolAdjustedDCA", "MomentumSMA", "RegimeSwitch", "Cash", "Buy and hold"):
    match = re.search(r"<tr><td>" + name + r"</td>(.*?)</tr>", html)
    values = re.findall(r"<td>([^<]*)</td>", match[1])
    print(name, *values)
    assert values[0] == expected_final[name], (name, values[0])
    buys = [r for r in orders if r["strategy"] == name and r["side"] == "buy"]
    if buys:
        assert int(values[-2]) == sum(r["status"] != "filled" for r in buys)
        assert int(values[-1]) == sum(r["status"] == "below_min_notional" for r in buys)
    if name == "VolAdjustedDCA":
        assert len(buys) > 4000 and all(r["status"] == "below_min_notional" for r in buys)
        assert values[0] == "1800.00 USD" and values[3] == "0.00%"
        assert "<strong>VolAdjustedDCA</strong>: no fills: every buy was below min_notional" in html
    if name == "DCA":
        assert values[0] == "1875.49 USD" and values[1] == "+0.00 USD"
    if name == "Cash":
        assert values[0] == "1800.00 USD" and values[3] == "0.00%"
    if name == "Buy and hold":
        assert float(values[3].rstrip("%")) > 99
PYTHON
then
  ok "minimum order value and comparison baselines"
else
  bad "minimum order value and comparison baselines"
fi

if "$BIN" run --input "$DATA" --strategy DipDCA --capital 1800 --order-amount 10 \
    --min-notional 1 --ledger "$OUT_DIR/dip.csv" --output "$OUT_DIR/dip.html" &&
    "$PYTHON" - "$DATA" "$OUT_DIR/dip.csv" "$OUT_DIR/dip.html" <<'PYTHON'
import csv, math, sys
from pathlib import Path

with open(sys.argv[1]) as f:
    bars = list(csv.DictReader(f))
with open(sys.argv[2]) as f:
    actual = [r for r in csv.DictReader(f) if r["status"] == "filled"]
cash, reserve, qty = 1800.0, 10.0, 0.0
expected = []
closes = [float(b["close"]) for b in bars]
for i, bar in enumerate(bars[1:]):
    if bar["timestamp"][:10] != bars[i]["timestamp"][:10]:
        reserve = min(cash, reserve + 10)
    if i < 167 or closes[i] > max(closes[i-167:i+1]) * 0.95 or reserve / 1.001 < 1:
        continue
    units = reserve / 1.001 / (float(bar["open"]) * 1.0005)
    qty += units
    cash -= reserve
    reserve = 0.0
    expected.append((bar["timestamp"][:19], units, cash))
assert len(expected) == len(actual) > 0
for (when, units, balance), row in zip(expected, actual):
    assert row["execution_time"][:19] == when
    assert math.isclose(float(row["quantity"]), units)
    assert abs(float(row["cash"]) - balance) < 1e-8
final = cash + qty * closes[-1]
assert f"Final Value</b></td><td>{final:.2f} units</td>" in Path(sys.argv[3]).read_text()
print(f"DipDCA uncapped: buys={len(actual)} reserve={reserve:.2f} cash={cash:.2f} final={final:.2f}")
PYTHON
then
  ok "independent DipDCA reserve and fills"
else
  bad "independent DipDCA reserve and fills"
fi

# Replay a resolved comparison and reject altered inputs before opening outputs.
mkdir -p "$OUT_DIR/replay"
manifest=$(mktemp -d "$OUT_DIR/replay/run.XXXXXX")/manifest.json
if "$BIN" run --input "$DATA" --strategy all --capital 1800 --order-amount 10 \
    --daily-limit 10 --min-notional 1 --save-manifest "$manifest" --output "$OUT_DIR/replay/run.html" &&
    "$BIN" replay --input "$DATA" --manifest "$manifest" --ledger "$OUT_DIR/replay/orders.csv" \
        --output "$OUT_DIR/replay/replay.html" &&
    cmp "$OUT_DIR/min.csv" "$OUT_DIR/replay/orders.csv" &&
    cmp "$OUT_DIR/replay/run.html" "$OUT_DIR/replay/replay.html" &&
    ! "$BIN" replay --input "$OUT_DIR/reference.csv" --manifest "$manifest" --output "$OUT_DIR/replay/invalid.html"; then
  ok "manifest replay and dataset mismatch detection"
else
  bad "manifest replay and dataset mismatch detection"
fi

# A rising market never triggers DipDCA. Replacing it with an unsupported
# Custom rule must fail even with matching executable and dataset hashes.
no_orders_dir=$(mktemp -d "$OUT_DIR/replay/no-orders.XXXXXX")
if "$BIN" run --input "$OUT_DIR/reference.csv" --strategy DipDCA --dip-lookback 2 \
    --capital 1000 --manifest-only --save-manifest "$no_orders_dir/valid.json" &&
    "$BIN" replay --input "$OUT_DIR/reference.csv" --manifest "$no_orders_dir/valid.json" \
        --ledger "$no_orders_dir/valid.csv" --output "$no_orders_dir/valid.html" &&
    [[ $(wc -l < "$no_orders_dir/valid.csv") -eq 1 ]] &&
    grep -Fq 'Final Value</b></td><td>1000.00 units</td>' "$no_orders_dir/valid.html"; then
  ok "supported strategy with no orders replays successfully"
else
  bad "supported strategy with no orders replays successfully"
fi

if "$PYTHON" - "$no_orders_dir" <<'PYTHON'
import json
import sys
from pathlib import Path

directory = Path(sys.argv[1])
manifest = json.loads((directory / "valid.json").read_text())
manifest["spec"]["strategies"] = [
    {"Custom": {"name": "CloseAboveOpen", "config": {"buy_when": "close > open", "amount": 100}}}
]
(directory / "custom.json").write_text(json.dumps(manifest))
PYTHON
then
  if ! "$BIN" replay --input "$OUT_DIR/reference.csv" --manifest "$no_orders_dir/custom.json" \
      --ledger "$no_orders_dir/custom.csv" --output "$no_orders_dir/custom.html" \
      --summary "$no_orders_dir/custom-summary.json" --equity "$no_orders_dir/custom-equity.json" \
      >"$no_orders_dir/custom.stdout" 2>"$no_orders_dir/custom.stderr" &&
      grep -Fq 'Unsupported Custom strategy "CloseAboveOpen"' "$no_orders_dir/custom.stderr" &&
      grep -Fq 'qbt strategies' "$no_orders_dir/custom.stderr" &&
      [[ ! -e "$no_orders_dir/custom.csv" && ! -e "$no_orders_dir/custom.html" &&
         ! -e "$no_orders_dir/custom-summary.json" && ! -e "$no_orders_dir/custom-equity.json" ]]; then
    ok "unsupported Custom strategy is rejected before writing replay artifacts"
  else
    bad "unsupported Custom strategy is rejected before writing replay artifacts"
  fi
else
  bad "create unsupported Custom replay fixture"
fi

echo "== RESULT: $pass passed, $fail failed =="
[[ "$fail" -eq 0 ]] && exit 0 || exit 1
