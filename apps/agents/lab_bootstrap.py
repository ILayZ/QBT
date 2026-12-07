"""Descriptive paired moving-block resampling of held-out, realized TWR paths."""

from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, Overflow, localcontext
from hashlib import sha256
from math import isqrt
from typing import NamedTuple

MIN_BARS = 64
RESAMPLES = 512
SEED_MAX = 2**64 - 1
METHOD = "paired_moving_block_twr_v1"
ONE = Decimal(1)
ZERO = Decimal(0)
STEP = Decimal("0.000000000001")


class Path(NamedTuple):
    growth: Decimal
    peak: Decimal
    trough: Decimal
    drawdown: Decimal


ORIGIN = Path(ONE, ONE, ONE, ZERO)


def config(seed: int) -> dict:
    if type(seed) is not int or not 0 <= seed <= SEED_MAX:
        raise ValueError("bootstrap seed must be an unsigned 64-bit integer")
    return {"method": METHOD, "seed": seed, "resamples": RESAMPLES, "percentiles": [5, 95]}


def _append(left: Path, right: Path) -> Path:
    cross_drawdown = ONE - left.growth * right.trough / left.peak
    return Path(left.growth * right.growth, max(left.peak, left.growth * right.peak),
                min(left.trough, left.growth * right.trough), max(left.drawdown, right.drawdown, cross_drawdown))


def _factors(events: list[dict], count: int) -> list[Decimal] | None:
    observations = [event for event in events if event["event"] == "observation"]
    if len(observations) != count or any(event["bar"] != i for i, event in enumerate(observations)):
        return None
    factors = []
    previous = ONE
    for event in observations:
        index = Decimal(event["twr_index"])
        if not index.is_finite() or index <= ZERO:
            # Compounding observations rounded to a zero index is undefined.
            return None
        factors.append(index / previous)
        previous = index
    return factors


def _blocks(factors: list[Decimal], length: int, starts: int) -> list[Path]:
    result = []
    for start in range(starts):
        growth = peak = trough = ONE
        drawdown = ZERO
        for position in range(start, start + length):
            growth *= factors[position]
            peak = max(peak, growth)
            trough = min(trough, growth)
            drawdown = max(drawdown, ONE - growth / peak)
        result.append(Path(growth, peak, trough, drawdown))
    return result


def _starts(seed: int, digest: str, population: int):
    # Domain separate each window; use rejection sampling to avoid modulo bias.
    key = b"qbt-lab-paired-block-v1:" + seed.to_bytes(8, "big") + bytes.fromhex(digest)
    limit = (2**64 // population) * population
    counter = 0
    while True:
        value = int.from_bytes(sha256(key + counter.to_bytes(8, "big")).digest()[:8], "big")
        counter += 1
        if value < limit:
            yield value % population


def _interval(draws: list[Decimal]) -> list[str]:
    draws.sort()
    # Nearest rank: ceil(p*n/100), one-based.
    return [
        format(draws[(p * RESAMPLES + 99) // 100 - 1].quantize(STEP) or ZERO, "f")
        for p in (5, 95)
    ]


def sample(participants: dict, selected: str, n: int, seed: int, digest: str, *, regular: bool) -> dict:
    if n < MIN_BARS:
        return {"status": "unavailable", "reason": "fewer_than_64_bars"}
    if not regular:
        return {"status": "unavailable", "reason": "irregular_bar_spacing"}
    block = isqrt(n)
    population = n - block + 1
    full_blocks, tail = divmod(n, block)
    try:
        # Fixed decimal context; no runtime math library/PRNG dependence.
        with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, Overflow])):
            baseline = _factors(participants["dca"]["events"], n)
            challenger = _factors(participants[selected]["events"], n)
            if baseline is None or challenger is None:
                return {"status": "unavailable", "reason": "missing_or_unusable_twr"}
            base_blocks = _blocks(baseline, block, population)
            challenger_blocks = _blocks(challenger, block, population)
            base_tail = _blocks(baseline, tail, population) if tail else []
            challenger_tail = _blocks(challenger, tail, population) if tail else []
            indices = _starts(seed, digest, population)
            gains, improvements = [], []
            for _ in range(RESAMPLES):
                base = contender = ORIGIN
                for _ in range(full_blocks):
                    pos = next(indices)
                    base = _append(base, base_blocks[pos])
                    contender = _append(contender, challenger_blocks[pos])
                if tail:
                    pos = next(indices)
                    base = _append(base, base_tail[pos])
                    contender = _append(contender, challenger_tail[pos])
                gains.append(contender.growth - base.growth)
                improvements.append(base.drawdown - contender.drawdown)
            # Match the report's bounded fixed-point input domain.
            if any(not gain.is_finite() or abs(gain) >= Decimal("1e40") for gain in gains):
                raise InvalidOperation
            return {"status": "available", "block_bars": block,
                    "return_advantage": _interval(gains), "drawdown_reduction": _interval(improvements)}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"status": "unavailable", "reason": "missing_or_unusable_twr"}
