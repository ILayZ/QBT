"""Recreate the frozen #450 Kraken CSV from the verified original member."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apps.agents.lab_prereg import file_digest, timestamp
from apps.agents.lab_rl_data import utc
from apps.agents.paper import decimal_text, load_json, parse_decimal

METADATA = Path(__file__).with_name("kraken-450")
START = "2023-01-01T00:00:00Z"
END = "2026-07-01T00:00:00Z"


def build(member: Path, out: Path) -> None:
    provenance = load_json((METADATA / "provenance.json").read_text(encoding="utf-8"))
    if file_digest(member) != provenance["archive_member_sha256"]:
        raise ValueError("Kraken archive member does not match the preregistration")
    sidecar = (METADATA / "valuation-only.json").read_bytes()
    markers = set(load_json(sidecar.decode("utf-8")))
    start, end = timestamp(START), timestamp(END)
    observed = {}
    with member.open(encoding="utf-8", newline="") as stream:
        for row in csv.reader(stream, strict=True):
            hour = datetime.fromtimestamp(int(row[0]), timezone.utc)
            if start <= hour < end:
                prices = tuple(decimal_text(parse_decimal(row[i], "trade price", positive=True)) for i in (1, 4))
                if hour in observed:
                    raise ValueError("duplicate Kraken candle")
                observed[hour] = prices
    rows = ["timestamp,open,close"]
    close = None
    for offset in range((end - start) // timedelta(hours=1)):
        hour = start + timedelta(hours=offset)
        marked = utc(hour) in markers
        if marked:
            if hour in observed or close is None:
                raise ValueError("valuation-only marker conflicts with the original archive")
            open_ = close
        else:
            if hour not in observed:
                raise ValueError("unmarked missing hour")
            open_, close = observed[hour]
        rows.append(f"{utc(hour)},{open_},{close}")
    out.mkdir(parents=True)
    (out / "bars.csv").write_bytes(("\n".join(rows) + "\n").encode())
    if file_digest(out / "bars.csv") != provenance["artifacts_sha256"]["bars.csv"]:
        raise ValueError("canonicalized bars do not match preregistration")
    (out / "valuation-only.json").write_bytes(sidecar)
    (out / "source.json").write_bytes((METADATA / "source.json").read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--member", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        build(args.member, args.out)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
