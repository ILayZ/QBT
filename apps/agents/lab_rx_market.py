"""Offline RX-03 market coverage, causal EUR marks and execution estimates."""

from __future__ import annotations

import argparse
import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path

from .lab_rx_protocol import HOUR, utc
from .paper import InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal

SCHEMA = "qbt.rx.market.v1"
SCENARIOS = {"zero": 0, "base": 1, "stress": 2}
BPS = Decimal(10_000)


def fields(value: object, names: str) -> dict:
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise InvalidInput("invalid market fixture fields")
    return value


def rows(value: object) -> list:
    if not isinstance(value, list):
        raise InvalidInput("expected market fixture list")
    return value


def label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput("expected market metadata")
    return value


def currency(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9]{2,20}", value):
        raise InvalidInput("expected uppercase asset code")
    return value


def price_decimal(value: object, precision: int) -> Decimal:
    if not isinstance(value, str) or re.fullmatch(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?", value) is None:
        raise InvalidInput("invalid market price")
    number = Decimal(value)
    if number <= 0 or -number.as_tuple().exponent > precision:
        raise InvalidInput("market price exceeds configured precision or is zero")
    return number


def utc_time(at: datetime) -> None:
    if at.utcoffset() != timedelta(0):
        raise InvalidInput("expected aware UTC lookup time")


def stamp(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Observation:
    at: datetime
    available: datetime
    mid: Decimal
    bid: Decimal | None
    ask: Decimal | None


@dataclass(frozen=True)
class Series:
    asset: str
    quote: str
    venue: str
    source: str
    license: str
    kind: str
    convention: str
    precision: int
    listed: datetime
    delisted: datetime | None
    cadence: timedelta
    outages: tuple[tuple[datetime, datetime], ...]
    observations: tuple[Observation, ...]
    published: tuple[datetime, ...]
    fingerprint: str

    @property
    def identity(self) -> tuple[str, ...]:
        return self.asset, self.quote, self.venue, self.source, self.convention, self.kind

    def lookup(self, at: datetime, max_age: timedelta, *, opening: bool) -> Observation | None:
        if (opening and self.convention != "hourly_open") or (not opening and self.convention == "hourly_open"):
            return None
        if at < self.listed or (self.delisted is not None and at >= self.delisted):
            return None
        idx = bisect_right(self.published, at) - 1
        if idx < 0:
            return None
        obs = self.observations[idx]
        age = at - obs.at
        if age > max_age or age >= self.cadence or (opening and age != timedelta(0)):
            return None
        if any(start <= at and end > obs.at for start, end in self.outages):
            return None
        return obs


def read_series(item: object) -> Series:
    data = fields(
        item, "asset quote venue source license kind convention precision listed delisted cadence outages rows",
    )
    asset, quote = currency(data["asset"]), currency(data["quote"])
    convention = data["convention"]
    precision, cadence = data["precision"], data["cadence"]
    if (
        asset == quote or data["kind"] not in ("venue", "proxy")
        or convention not in ("hourly_open", "hourly_close", "snapshot")
        or type(precision) is not int or not 0 <= precision <= 18
        or type(cadence) is not int or not 1 <= cadence <= 86_400
        or (convention != "snapshot" and cadence != 3600)
    ):
        raise InvalidInput("invalid market series definition")
    listed = utc(data["listed"])
    delisted = utc(data["delisted"]) if data["delisted"] is not None else None
    if delisted is not None and delisted <= listed:
        raise InvalidInput("invalid market listing range")
    outages = []
    for row in rows(data["outages"]):
        gap = fields(row, "start end")
        start, end = utc(gap["start"]), utc(gap["end"])
        if start >= end or (outages and start < outages[-1][1]):
            raise InvalidInput("invalid market outage intervals")
        outages.append((start, end))
    observations = []
    for row in rows(data["rows"]):
        bar = fields(row, "at available mid bid ask")
        at, available = utc(bar["at"]), utc(bar["available"])
        mid = price_decimal(bar["mid"], precision)
        bid, ask = [
            price_decimal(bar[k], precision) if bar[k] is not None else None for k in ("bid", "ask")
        ]
        if (
            available < at or at < listed or (delisted is not None and at >= delisted)
            or (convention != "snapshot" and (at.minute or at.second or at.microsecond))
            or (observations and (at <= observations[-1].at or available <= observations[-1].available))
            or (bid is None) != (ask is None) or (bid is not None and not bid <= mid <= ask)
            or any(start <= at < end for start, end in outages)
        ):
            raise InvalidInput("invalid or unaligned market observation")
        observations.append(Observation(at, available, mid, bid, ask))
    return Series(
        asset, quote, label(data["venue"]), label(data["source"]), label(data["license"]),
        data["kind"], convention, precision, listed, delisted, timedelta(seconds=cadence), tuple(outages),
        tuple(observations), tuple(obs.available for obs in observations), hash_bytes(json_bytes(data)),
    )


@dataclass(frozen=True)
class Leg:
    series: Series
    observation: Observation
    inverse: bool = False

    def rate(self, side: str) -> Decimal:
        obs = self.observation
        if side == "buy" and obs.ask is not None:
            return Decimal(1) / obs.bid if self.inverse else obs.ask
        if side == "sell" and obs.bid is not None:
            return Decimal(1) / obs.ask if self.inverse else obs.bid
        return Decimal(1) / obs.mid if self.inverse else obs.mid


@dataclass(frozen=True)
class Price:
    legs: tuple[Leg, ...]
    at: datetime

    @property
    def timestamp(self) -> datetime:
        return min((leg.observation.at for leg in self.legs), default=self.at)

    @property
    def coverage(self) -> str:
        return "proxy" if any(leg.series.kind == "proxy" for leg in self.legs) else "exact"

    @property
    def eur_mid(self) -> Decimal:
        with localcontext(Context(prec=50)):
            result = Decimal(1)
            for leg in self.legs:
                result *= leg.rate("mid")
            return result


@dataclass(frozen=True)
class Schedule:
    asset: str
    quote: str
    venue: str
    version: str
    effective: datetime
    available: datetime
    expires: datetime | None
    basis: str
    maker: Decimal
    taker: Decimal
    minimum: Decimal
    step: Decimal
    spread: Decimal
    slippage: Decimal
    fx: Decimal
    fee_currency: str
    reject: bool


def read_schedule(item: object) -> Schedule:
    data = fields(
        item, "asset quote venue version effective available expires basis maker_bps taker_bps "
        "minimum step half_spread_bps slippage_bps fx_bps fee_currency reject",
    )
    effective, available = utc(data["effective"]), utc(data["available"])
    expires = utc(data["expires"]) if data["expires"] is not None else None
    fee_basis = data["basis"]
    fee_currency = data["fee_currency"]
    if (
        fee_basis not in ("historical", "assumed") or fee_currency not in ("base", "quote")
        or type(data["reject"]) is not bool or (expires is not None and expires <= effective)
    ):
        raise InvalidInput("invalid execution schedule")
    rates = [
        parse_decimal(data[key], key) for key in
        ("maker_bps", "taker_bps", "half_spread_bps", "slippage_bps", "fx_bps")
    ]
    if sum(rates) * max(SCENARIOS.values()) >= BPS:
        raise InvalidInput("execution schedule rates too large")
    maker, taker, spread, slippage, fx = rates
    return Schedule(
        currency(data["asset"]), currency(data["quote"]), label(data["venue"]), label(data["version"]),
        effective, available, expires, fee_basis, maker, taker, parse_decimal(data["minimum"], "minimum"),
        price_decimal(data["step"], 18), spread, slippage, fx, fee_currency, data["reject"],
    )


@dataclass(frozen=True)
class Fill:
    status: str
    price: Price | None = None
    schedule: Schedule | None = None
    gross_units: Decimal = Decimal(0)
    net_units: Decimal = Decimal(0)
    eur: Decimal = Decimal(0)
    fee: Decimal = Decimal(0)
    fee_currency: str | None = None
    fx_cost_eur: Decimal = Decimal(0)


class MarketData:
    def __init__(
        self, series: tuple[Series, ...], schedules: tuple[Schedule, ...], fingerprint: str, max_age: timedelta,
    ) -> None:
        if max_age <= timedelta(0):
            raise InvalidInput("max market age must be positive")
        series_keys = {dataset.identity for dataset in series}
        schedule_keys = {(s.asset, s.quote, s.venue, s.basis, s.effective, s.available) for s in schedules}
        if len(series_keys) != len(series) or len(schedule_keys) != len(schedules):
            raise InvalidInput("ambiguous market series or execution schedule")
        self.series = series
        self.schedules = schedules
        self.fingerprint = fingerprint
        self.max_age = max_age
        self._pairs: dict[tuple[str, str], list[Series]] = {}
        self._assets: dict[str, list[Series]] = {}
        for dataset in series:
            self._pairs.setdefault((dataset.asset, dataset.quote), []).append(dataset)
            self._assets.setdefault(dataset.asset, []).append(dataset)

    @classmethod
    def load(cls, path: Path, *, max_age: timedelta = HOUR, expected_sha256: str | None = None) -> MarketData:
        try:
            raw = path.read_bytes()
            fingerprint = hash_bytes(raw)
            if expected_sha256 is not None and fingerprint != expected_sha256:
                raise InvalidInput("market fixture fingerprint mismatch")
            data = fields(load_json(raw.decode("utf-8")), "schema series schedules")
            if data["schema"] != SCHEMA:
                raise InvalidInput("unknown market fixture schema")
            return cls(
                tuple(map(read_series, rows(data["series"]))),
                tuple(map(read_schedule, rows(data["schedules"]))), fingerprint, max_age,
            )
        except (OSError, ValueError, ArithmeticError):
            raise InvalidInput("invalid market fixture or fingerprint") from None

    def _fx(self, base: str, at: datetime, *, venue: str | None = None) -> list[Leg]:
        legs = []
        for pair, inverse in (((base, "EUR"), False), (("EUR", base), True)):
            for series in self._pairs.get(pair, ()):
                if venue is not None and (series.kind != "venue" or series.venue != venue):
                    continue
                obs = series.lookup(at, self.max_age, opening=False)
                if obs is not None:
                    legs.append(Leg(series, obs, inverse))
        return legs

    def _price(self, asset: str, at: datetime, *, opening: bool, direct_eur: bool = False) -> Price | None:
        utc_time(at)
        if asset == "EUR":
            return None if opening else Price((), at)
        candidates = []
        for series in self._assets.get(asset, ()):
            if (opening and series.kind != "venue") or (direct_eur and series.quote != "EUR"):
                continue
            obs = series.lookup(at, self.max_age, opening=opening)
            if obs is None:
                continue
            leg = Leg(series, obs)
            if series.quote == "EUR":
                candidates.append(Price((leg,), at))
            else:
                for fx in self._fx(series.quote, at, venue=series.venue if opening else None):
                    candidates.append(Price((leg, fx), at))
        if not opening and not direct_eur:
            for fx in self._fx(asset, at):
                if fx.inverse:
                    candidates.append(Price((fx,), at))
        if not candidates:
            return None
        # Direct exact outranks exact crosses, followed by proxy paths. Ties use freshness and stable metadata.
        best = min((p.coverage == "proxy", len(p.legs)) for p in candidates)
        eligible = [p for p in candidates if (p.coverage == "proxy", len(p.legs)) == best]
        return max(eligible, key=lambda p: (p.timestamp, tuple(leg.series.identity for leg in p.legs)))

    def mark(self, asset: str, at: datetime) -> Price | None:
        return self._price(asset, at, opening=False)

    def quote(self, asset: str, at: datetime) -> tuple[Decimal, datetime] | None:
        mark = self.mark(asset, at)
        return (mark.eur_mid, mark.timestamp) if mark is not None else None

    def opening(self, asset: str, at: datetime, *, direct_eur: bool = False) -> Price | None:
        return self._price(asset, at, opening=True, direct_eur=direct_eur)

    def schedule(self, price: Price) -> Schedule | None:
        series = price.legs[0].series
        return max((
            row for row in self.schedules
            if (row.asset, row.quote, row.venue) == (series.asset, series.quote, series.venue)
            and max(row.available, row.effective) <= price.at and (row.expires is None or price.at < row.expires)
        ), key=lambda row: (row.basis == "historical", row.effective, row.available), default=None)

    def trade(
        self, asset: str, at: datetime, amount: Decimal, *, side: str = "buy", liquidity: str = "taker",
        scenario: str = "base", direct_eur: bool = False,
    ) -> Fill:
        """Estimate one fill; amount is a EUR buy budget or base-inventory sell cap."""
        if side not in ("buy", "sell") or liquidity not in ("maker", "taker") or scenario not in SCENARIOS:
            raise InvalidInput("invalid execution request")
        if not amount.is_finite() or amount < 0:
            raise InvalidInput("invalid execution amount")
        price = self.opening(asset, at, direct_eur=True) if direct_eur else self.opening(asset, at)
        if price is None:
            return Fill("no_open")
        schedule = self.schedule(price)
        if schedule is None:
            return Fill("unknown_cost", price)
        if schedule.reject:
            return Fill("venue_reject", price, schedule)
        with localcontext(Context(prec=50)):
            scale = Decimal(SCENARIOS[scenario]) / BPS
            direction = 1 if side == "buy" else -1
            base_leg = price.legs[0]
            spread = schedule.spread if base_leg.observation.bid is None else Decimal(0)
            rate = base_leg.rate(side) * (1 + direction * scale * (spread + schedule.slippage))
            fx_rate = price.legs[1].rate(side) if len(price.legs) == 2 else Decimal(1)
            fx_charge = scale * schedule.fx if len(price.legs) == 2 else Decimal(0)
            fee_rate = (schedule.maker if liquidity == "maker" else schedule.taker) * scale
            base_fee = fee_rate if schedule.fee_currency == "base" else Decimal(0)
            quote_fee = fee_rate if schedule.fee_currency == "quote" else Decimal(0)
            if side == "buy":
                units = amount / (rate * (1 + quote_fee) * fx_rate * (1 + fx_charge))
            else:
                units = amount / (1 + base_fee)
            gross = (units // schedule.step) * schedule.step
            notional = gross * rate
            if gross == 0 or gross * base_leg.rate(side) < schedule.minimum:
                return Fill("dust", price, schedule)
            cash = notional * (1 + direction * quote_fee) * fx_rate
            fx_cost = cash * fx_charge
            return Fill(
                "filled", price, schedule, gross, gross * (1 - direction * base_fee),
                cash + direction * fx_cost, gross * base_fee + notional * quote_fee,
                asset if schedule.fee_currency == "base" else base_leg.series.quote, fx_cost,
            )


def price_evidence(price: Price | None) -> dict | None:
    if price is None:
        return None
    return {
        "coverage": price.coverage,
        "eur_mid": decimal_text(price.eur_mid),
        "legs": [
            {
                "dataset_sha256": leg.series.fingerprint,
                "observed_at": stamp(leg.observation.at),
                "available_at": stamp(leg.observation.available),
                "inverse": leg.inverse,
            }
            for leg in price.legs
        ],
    }


def coverage(market: MarketData, inventory: object) -> dict:
    """Audit the whole declared inventory, including explicit unsupported assets."""
    manifest = fields(inventory, "schema assets times")
    if manifest["schema"] != "qbt.rx.market.inventory.v1":
        raise InvalidInput("unknown market inventory schema")
    assets = {}
    for value in rows(manifest["assets"]):
        item = fields(value, "asset full_execution")
        asset = currency(item["asset"])
        if asset in assets or type(item["full_execution"]) is not bool:
            raise InvalidInput("invalid market inventory asset")
        assets[asset] = item["full_execution"]
    if not assets:
        raise InvalidInput("empty market inventory")
    matrix = {asset: [] for asset in sorted(assets)}
    eligible_full, eligible_matched = [], []
    previous = None
    for value in rows(manifest["times"]):
        entry = fields(value, "at positions matched_funded")
        at = utc(entry["at"])
        if (previous is not None and at <= previous) or type(entry["matched_funded"]) is not bool:
            raise InvalidInput("invalid market inventory times")
        previous = at
        if not isinstance(entry["positions"], dict) or set(entry["positions"]) != set(assets):
            raise InvalidInput("all inventory assets need explicit position status at each time")
        statuses = entry["positions"]
        if any(s not in ("none", "dust", "material") for s in statuses.values()):
            raise InvalidInput("invalid market position status")
        stamp_at = stamp(at)
        full_ready = True
        for asset, asset_rows in matrix.items():
            mark, opening = market.mark(asset, at), market.opening(asset, at)
            schedule = market.schedule(opening) if opening is not None else None
            executable = schedule is not None and not schedule.reject
            material = statuses[asset] == "material"
            full_ready &= (not material or mark is not None) and (not assets[asset] or executable)
            asset_rows.append({
                "at": stamp_at, "mark": price_evidence(mark), "open": price_evidence(opening),
                "schedule": schedule.version if schedule else None,
                "cost_basis": schedule.basis if schedule else None,
                "execution_status": (
                    "no_open" if opening is None else "unknown_cost" if schedule is None
                    else "venue_reject" if schedule.reject else "eligible"
                ),
                "position_status": statuses[asset], "material_unpriced": material and mark is None,
            })
        if full_ready:
            eligible_full.append(stamp_at)
        btc = market.opening("BTC", at)
        if entry["matched_funded"] and btc and len(btc.legs) == 1 and btc.legs[0].series.quote == "EUR":
            schedule = market.schedule(btc)
            if schedule is not None and not schedule.reject:
                eligible_matched.append(stamp_at)
    if previous is None:
        raise InvalidInput("empty market inventory times")
    coverage_counts = {}
    for asset, asset_rows in matrix.items():
        coverage_counts[asset] = {"exact": 0, "proxy": 0, "missing": 0}
        for row in asset_rows:
            key = row["mark"]["coverage"] if row["mark"] else "missing"
            coverage_counts[asset][key] += 1
    return {
        "schema": "qbt.rx.market.coverage.v1",
        "fixture_sha256": market.fingerprint,
        "inventory_sha256": hash_bytes(json_bytes(inventory)),
        "max_age_seconds": market.max_age // timedelta(seconds=1),
        "series": [
            {
                "asset": series.asset, "quote": series.quote, "venue": series.venue, "source": series.source,
                "kind": series.kind, "license": series.license, "convention": series.convention,
                "precision": series.precision, "cadence_seconds": series.cadence // timedelta(seconds=1),
                "listed": stamp(series.listed), "delisted": stamp(series.delisted) if series.delisted else None,
                "outages": [{"start": stamp(start), "end": stamp(end)} for start, end in series.outages],
                "rows": len(series.observations), "dataset_sha256": series.fingerprint,
                "first_observed": stamp(series.observations[0].at) if series.observations else None,
                "last_observed": stamp(series.observations[-1].at) if series.observations else None,
                "first_available": stamp(series.published[0]) if series.published else None,
                "last_available": stamp(series.published[-1]) if series.published else None,
            }
            for series in market.series
        ],
        "coverage_counts": coverage_counts, "matrix": matrix,
        "eligible_full": eligible_full, "eligible_matched_btc": eligible_matched,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", type=Path, required=True)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--expected-market-sha256")
    args = parser.parse_args()
    try:
        market = MarketData.load(args.market, expected_sha256=args.expected_market_sha256)
        report = coverage(market, load_json(args.inventory.read_text(encoding="utf-8")))
        with args.out.open("xb") as output:
            output.write(json_bytes(report) + b"\n")
    except (OSError, ValueError, ArithmeticError):
        parser.exit(2, "RX market audit failed: invalid fixture, inventory, fingerprint, or output\n")


if __name__ == "__main__":
    main()
