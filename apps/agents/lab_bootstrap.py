"""Descriptive paired moving-block resampling of held-out, realized TWR paths."""

import re
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
from hashlib import sha256
from math import isqrt
from typing import NamedTuple

from .paper import InvalidInput

MIN_BARS = 64
RESAMPLES = 512
SEED_MAX = 2**64 - 1
METHOD = "paired_moving_block_twr_v1"
ONE = Decimal(1)
ZERO = Decimal(0)
STEP = Decimal("0.000000000001")
_TWR_INDEX = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,12})?")


class Path(NamedTuple):
    growth: Decimal
    peak: Decimal
    trough: Decimal
    drawdown: Decimal


ORIGIN = Path(ONE, ONE, ONE, ZERO)


def config(seed: int) -> dict:
    if type(seed) is not int or not 0 <= seed <= SEED_MAX:
        raise InvalidInput("bootstrap seed must be an unsigned 64-bit integer")
    return {"method": METHOD, "seed": seed, "resamples": RESAMPLES, "percentiles": [5, 95]}


def validate_config(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise InvalidInput("unsupported bootstrap configuration")
    percentiles = raw.get("percentiles")
    if (type(raw.get("resamples")) is not int or not isinstance(percentiles, list)
            or any(type(percentile) is not int for percentile in percentiles)):
        raise InvalidInput("bootstrap resamples and percentiles must be integers")
    expected = config(raw.get("seed"))
    if expected != raw:
        raise InvalidInput("unsupported bootstrap configuration")
    return expected


def _append(left: Path, right: Path) -> Path:
    cross_drawdown = ONE - left.growth * right.trough / left.peak
    return Path(left.growth * right.growth, max(left.peak, left.growth * right.peak),
                min(left.trough, left.growth * right.trough), max(left.drawdown, right.drawdown, cross_drawdown))


def _factors(participants: dict, policy: str, count: int) -> list[Decimal] | None:
    message = f"malformed comparator TWR observations for {policy}"
    participant = participants.get(policy)
    events = participant.get("events") if isinstance(participant, dict) else None
    if not isinstance(events, list):
        raise InvalidInput(message)
    observations = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            raise InvalidInput(message)
        if event["event"] != "observation":
            continue
        bar, raw = event.get("bar"), event.get("twr_index")
        if (type(bar) is not int or bar != len(observations)
                or not isinstance(raw, str) or _TWR_INDEX.fullmatch(raw) is None):
            raise InvalidInput(message)
        observations.append(Decimal(raw))
    if len(observations) != count:
        raise InvalidInput(message)
    if ZERO in observations:
        # A valid published index can round to zero. A ratio through it
        # cannot represent the underlying path; abstain after validating it.
        return None
    return [index / previous for index, previous in zip(observations, [ONE, *observations[:-1]], strict=True)]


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
        with localcontext(Context(
            prec=64, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, Overflow, DivisionByZero],
        )):
            baseline = _factors(participants, "dca", n)
            challenger = _factors(participants, selected, n)
            if baseline is None or challenger is None:
                return {"status": "unavailable", "reason": "missing_or_unusable_twr"}
            base_blocks = _blocks(baseline, block, population)
            challenger_blocks = _blocks(challenger, block, population)
            # The last draw still has the full block's start population.
            # Precompute only its prefix instead of visiting discarded values.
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
    except (InvalidOperation, Overflow, DivisionByZero):
        return {"status": "unavailable", "reason": "missing_or_unusable_twr"}
