#!/usr/bin/env python3
"""Offline, paired, fixed-notional entry-timing benchmark. No network."""
import argparse
import csv
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from decimal import getcontext
from fractions import Fraction
from pathlib import Path

getcontext().prec = 50
HOUR = timedelta(hours=1)
SPEC = {
    "version": "qbt-timing-offline-v1",
    "dip": "0.005", "fee": "0.001", "slippage": "0.0005", "usd_per_event": "100",
    "history_bars": 6, "minimum_events": 40, "minimum_advantage_bps": "5",
    "entry": {"buy": "t+1 open", "wait": "t+2 open"},
    "exit": "t+3 open, same for all policies",
    "cohort": "contiguous hourly holdout CSV; independent fixed-notional events, not portfolio returns",
    "primary": "mean net return advantage in bps vs each fixed baseline",
    "passing": "at least 40 events and +5 bps against both baselines; descriptive, not statistical proof",
}
def canonical(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
def digest(s):
    return hashlib.sha256(s).hexdigest()
def stamp(x):
    return datetime.strptime(x, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
def load_bars(p):
    rows = []
    with p.open(newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if reader.fieldnames != ["bar_open", "open", "close"]:
            raise ValueError("CSV header must be bar_open,open,close")
        for r in reader:
            if None in r or any(x is None for x in r.values()):
                raise ValueError("bad candle row")
            t = stamp(r["bar_open"])
            o, c = D(r["open"]), D(r["close"])
            if not all(x.is_finite() and x > 0 for x in (o, c)):
                raise ValueError("prices must be positive finite decimals")
            if t.minute or t.second or (rows and t - stamp(rows[-1]["bar_open"]) != HOUR):
                raise ValueError("candles must be contiguous, ascending UTC hours")
            rows.append(r)
    if len(rows) < SPEC["history_bars"] + 3:
        raise ValueError("insufficient candles")
    return rows
def observations(rows):
    n = SPEC["history_bars"]
    return [
        (i, {"id": rows[i]["bar_open"], "closed_bars": rows[i-n+1:i+1]})
        for i in range(n-1, len(rows)-3)
        if Fraction(D(rows[i]["close"])) <= Fraction(D(rows[i]["open"])) * (1-Fraction(D(SPEC["dip"])))
    ]
def packet(p, rows):
    obs = [o for _, o in observations(rows)]
    core = {"spec": SPEC, "holdout_sha256": digest(p.read_bytes()), "observations": obs}
    return {**core, "freeze_sha256": digest(canonical(core))}
def net(entry, exit):
    slip, fee = D(SPEC["slippage"]), D(SPEC["fee"])
    return exit * (1-slip) * (1-fee) / (entry * (1+slip) * (1+fee)) - 1
def replay(p, decisions=None):
    rows = load_bars(p)
    freeze = packet(p, rows)["freeze_sha256"]
    obs = observations(rows)
    ids = {x["id"] for _, x in obs}
    choices = None
    if decisions is not None:
        if decisions.get("freeze_sha256") != freeze:
            raise ValueError("decisions are not bound to this frozen cohort")
        choices = decisions.get("decisions")
        if (not isinstance(choices, dict) or set(choices) != ids
                or any(a not in ("buy", "wait") for a in choices.values())):
            raise ValueError("need exactly one buy/wait decision per frozen event")
    returns = {"always_buy": [], "always_wait": []}
    if choices is not None:
        returns["candidate"] = []
    for i, event in obs:
        out = D(rows[i+3]["open"])
        a, b = [net(D(rows[i+k]["open"]), out) for k in (1, 2)]
        returns["always_buy"].append(a)
        returns["always_wait"].append(b)
        if choices is not None:
            returns["candidate"].append(a if choices[event["id"]] == "buy" else b)
    n = len(obs)
    means = {k: (sum(v, D(0))*10000 / n if n else None) for k,v in returns.items()}
    edge = {k: means["candidate"]-means[k] for k in ("always_buy", "always_wait")} if n and choices is not None else {}
    def fmt(m):
        return {k: str(v.quantize(D("0.000001"))) if v is not None else None for k, v in m.items()}

    gate = None if choices is None else n >= SPEC["minimum_events"] and all(
        v >= D(SPEC["minimum_advantage_bps"]) for v in edge.values()
    )
    return {"freeze_sha256": freeze, "events": n, "mean_net_return_bps": fmt(means),
            "candidate_advantage_bps": fmt(edge),
            "descriptive_gate": gate}
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["freeze","replay"])
    parser.add_argument("candles", type=Path)
    parser.add_argument("--decisions", type=Path)
    a = parser.parse_args()
    def no_dupes(pairs):
        out = {}
        for k,v in pairs:
            if k in out:
                raise ValueError("duplicate JSON key")
            out[k] = v
        return out
    if a.mode == "freeze" and a.decisions:
        parser.error("--decisions applies only to replay")
    if a.mode == "freeze":
        result = packet(a.candles, load_bars(a.candles))
    else:
        decisions = json.loads(a.decisions.read_text(), object_pairs_hook=no_dupes) if a.decisions else None
        result = replay(a.candles, decisions)
    print(json.dumps(result, indent=2, sort_keys=True))
if __name__ == "__main__":
    main()
