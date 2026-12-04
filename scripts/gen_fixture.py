"""Write a deterministic hourly OHLCV fixture for benchmarks."""

import argparse
import hashlib
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

MASK = (1 << 64) - 1
START = datetime(2020, 1, 1, tzinfo=timezone.utc)
START_PRICE = 40000.0


def generate(bars, seed, out):
    if bars < 1:
        raise ValueError("--bars must be at least 1")
    state = seed & MASK

    def draw():
        nonlocal state
        state = (6364136223846793005 * state + 1442695040888963407) & MASK
        return (state >> 11) / 2**53

    lines = ["timestamp,open,high,low,close,volume"]
    close = START_PRICE
    for i in range(bars):
        timestamp = START + timedelta(hours=i)
        open_ = close
        close = open_ * math.exp((draw() - 0.5) * 0.004)
        high = max(open_, close) * 1.001
        low = min(open_, close) * 0.999
        volume = 100 + 900 * draw()
        lines.append(
            f"{timestamp:%Y-%m-%dT%H:%M:%SZ},{open_:.2f},{high:.2f},{low:.2f},"
            f"{close:.2f},{volume:.2f}"
        )
    data = ("\n".join(lines) + "\n").encode()
    Path(out).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=int, default=100000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(generate(args.bars, args.seed, args.out))


if __name__ == "__main__":
    main()
