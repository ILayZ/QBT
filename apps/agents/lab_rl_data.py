"""Offline, closed-hour BTC/USD import and causal walk-forward preparation."""

import argparse
import csv
import io
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .lab import contribution_schedule
from .lab_prereg import canonical, digest, timestamp
from .lab_rl_protocol import fields, protocol_digest
from .paper import MAX_BARS, Bar, decimal_text, load_json, parse_decimal

HOUR = timedelta(hours=1)
HEADER = ["timestamp", "open", "close"]
FEATURES = ["return_1h", "return_24h", "volatility_24h", "candle_return"]
BOUNDARIES = ("train_start", "validation_start", "test_start", "test_end")


def utc(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def bars_csv(bars: list[Bar]) -> bytes:
    lines = [",".join(HEADER)]
    lines.extend(f"{utc(b.timestamp)},{decimal_text(b.open)},{decimal_text(b.close)}" for b in bars)
    return ("\n".join(lines) + "\n").encode()


def ingest(raw: bytes, source: dict) -> tuple[list[Bar], dict]:
    fields(source, {"symbol", "venue", "rights", "as_of", "convention"})
    if source["symbol"] != "BTC/USD" or source["convention"] != "utc-hour-open":
        raise ValueError("expected BTC/USD with utc-hour-open timestamps")
    for key in ("venue", "rights"):
        if not isinstance(source[key], str) or not source[key].strip():
            raise ValueError(f"source {key} required")
    cutoff = timestamp(source["as_of"])
    if cutoff > datetime.now(timezone.utc):
        raise ValueError("as_of must not be in the future")
    rows = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if next(rows, []) != HEADER:
        raise ValueError("expected timestamp,open,close header")
    bars = []
    for line, row in enumerate(rows, 2):
        if len(row) != 3:
            raise ValueError(f"row {line}: expected three columns")
        try:
            t = timestamp(row[0])
        except ValueError as exc:
            raise ValueError(f"row {line}: invalid UTC timestamp") from exc
        if t.minute or t.second:
            raise ValueError(f"row {line}: expected full UTC hour")
        if bars and t != bars[-1].timestamp + HOUR:
            raise ValueError(f"row {line}: duplicate, unordered or missing hour")
        if t > cutoff - HOUR:
            raise ValueError(f"row {line}: bar not yet closed at as_of")
        bars.append(Bar(t, parse_decimal(row[1], f"row {line} open", positive=True),
                        parse_decimal(row[2], f"row {line} close", positive=True)))
    if not bars:
        raise ValueError("no bars")
    return bars, {
        "source": source, "source_sha256": digest(raw), "bars_sha256": digest(bars_csv(bars)),
        "start": utc(bars[0].timestamp), "end_exclusive": utc(bars[-1].timestamp + HOUR), "rows": len(bars),
    }


def observations(bars: list[Bar]) -> list[tuple]:
    """Each emitted vector is available at its own close, starting at bar 24."""
    closes = [float(b.close) for b in bars]
    returns = [0.0] + [closes[i] / closes[i - 1] - 1 for i in range(1, len(bars))]
    result = []
    for i in range(24, len(bars)):
        sample = returns[i - 23:i + 1]
        mean = math.fsum(sample) / 24
        volatility = math.sqrt(math.fsum((r - mean) ** 2 for r in sample) / 24)
        result.append((returns[i], closes[i] / closes[i - 24] - 1, volatility, closes[i] / float(bars[i].open) - 1))
    return result


def transform(rows: list[tuple], train_size: int) -> tuple[list[tuple], dict]:
    """Expanding training moments, then fixed validation and test moments."""
    means = [0.0] * len(FEATURES)
    m2 = [0.0] * len(FEATURES)
    scales = [1.0] * len(FEATURES)
    normalized = []
    for n, row in enumerate(rows, 1):
        if n <= train_size:
            for j, x in enumerate(row):
                delta = x - means[j]
                means[j] += delta / n
                m2[j] += delta * (x - means[j])
                scales[j] = math.sqrt(max(m2[j], 0) / n) or 1.0
        normalized.append(tuple((x - means[j]) / scales[j] for j, x in enumerate(row)))
    return normalized, {"n": train_size, "mean": means, "scale": scales}


def intervals(bars: list[Bar], folds: list[dict]) -> list[list[int]]:
    splits = []
    for fold in folds:
        indices = [(timestamp(fold[key]) - bars[0].timestamp) // HOUR for key in BOUNDARIES]
        if indices[2] - indices[1] > MAX_BARS:
            raise ValueError("validation slice exceeds comparator capacity")
        if indices[0] < 24 or indices[3] > len(bars):
            raise ValueError("fold outside data coverage or missing 24-hour warm-up")
        if indices[1] - indices[0] <= 168:
            raise ValueError("training requires more than the 168-hour pilot")
        if splits and (indices[0] != splits[0][0] or indices[1] <= splits[-1][1]):
            raise ValueError("folds must use expanding training windows")
        splits.append(indices)
    return splits


def write_slice(path: Path, bars: list[Bar], vectors: list[tuple], lab: dict) -> dict:
    path.mkdir(parents=True)
    prices = bars_csv(bars)
    lines = [",".join(["timestamp", *FEATURES])]
    for bar, vector in zip(bars, vectors, strict=True):
        lines.append(",".join([utc(bar.timestamp), *map(str, vector)]))
    features = ("\n".join(lines) + "\n").encode()
    (path / "bars.csv").write_bytes(prices)
    (path / "features.csv").write_bytes(features)
    schedule = contribution_schedule(len(bars), lab, 0)
    return {
        "start": utc(bars[0].timestamp), "end_exclusive": utc(bars[-1].timestamp + HOUR),
        "context_start": utc(bars[0].timestamp - 24 * HOUR), "rows": len(bars),
        "bars_sha256": digest(prices), "features_sha256": digest(features),
        "eligible_tranches": len(schedule),
        "excluded_deposits": len(range(0, len(bars), lab["every_bars"])) - len(schedule),
        "excluded_proposal_rows": 2,
        "excluded_deposit_start_rows": lab["max_deferral_bars"] + 1,
        "reset": {"start_bar": 0, "queue": [], "first": "defer"},
    }


def build(raw: bytes, source: dict, out: Path, plan: dict, expected: str) -> dict:
    if protocol_digest(plan) != expected:
        raise ValueError("protocol digest mismatch")
    bars, provenance = ingest(raw, source)
    if provenance["bars_sha256"] != plan["bars_sha256"]:
        raise ValueError("canonical bars digest mismatch")
    splits = intervals(bars, plan["folds"])
    vectors = observations(bars)
    out.mkdir(parents=True)
    (out / "bars.csv").write_bytes(bars_csv(bars))
    report = {
        "version": "qbt-lab-rl-data-v1", "protocol_sha256": expected, "provenance": provenance,
        "features": FEATURES, "warmup_rows": 24, "folds": [],
    }
    for i, bounds in enumerate(splits):
        start, validation, _, end = bounds
        transformed, fit = transform(vectors[start - 24:end - 24], validation - start)
        fold = {"fit": fit}
        for name, a, b in zip(("train", "validation", "test"), bounds[:-1], bounds[1:], strict=True):
            fold[name] = write_slice(out / f"fold-{i}" / name, bars[a:b], transformed[a - start:b - start], plan["lab"])
        report["folds"].append(fold)
    (out / "manifest.json").write_bytes(canonical(report))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--protocol", type=Path)
    parser.add_argument("--verify")
    args = parser.parse_args()
    if (args.protocol is None) != (args.verify is None):
        parser.error("supply both --protocol and --verify to build splits")
    try:
        raw = args.bars.read_bytes()
        source = load_json(args.source.read_text(encoding="utf-8"))
        if args.protocol:
            plan = load_json(args.protocol.read_text(encoding="utf-8"))
            build(raw, source, args.out, plan, args.verify)
        else:
            bars, provenance = ingest(raw, source)
            args.out.mkdir(parents=True)
            (args.out / "bars.csv").write_bytes(bars_csv(bars))
            (args.out / "provenance.json").write_bytes(canonical(provenance))
    except (OSError, ValueError, csv.Error, RecursionError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
