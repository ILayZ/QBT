"""Import historical Binance spot candles into a QBT project."""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException

from market_data import (
    BinanceSpotKlines,
    EPOCH,
    ImportFailed,
    MILLISECOND,
    iso_timestamp,
    to_csv,
    validate_time_range,
)
from projects import access_mode
from shared import (
    DATASET_LABEL_PATTERN,
    MAX_DATASET_BYTES,
    connect,
    initialize,
    project_quotas,
)

DATASET_LABEL_RE = re.compile(DATASET_LABEL_PATTERN)


def validate_dataset_label(value: str, field: str) -> str:
    if not isinstance(value, str) or DATASET_LABEL_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {field}: must match {DATASET_LABEL_PATTERN}")
    return value


def request_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Provide an ISO 8601 timestamp") from exc
    if timestamp.tzinfo is None:
        raise argparse.ArgumentTypeError("Provide a timezone")
    utc = timestamp.astimezone(UTC)
    if utc.minute or utc.second or utc.microsecond:
        raise argparse.ArgumentTypeError("Provide an exact hour-aligned UTC timestamp")
    return utc


def import_snapshot(args, *, now_ms=None):
    validate_dataset_label(args.dataset_symbol, "--dataset-symbol")
    validate_dataset_label(args.quote_currency, "--quote-currency")
    if args.start >= args.end:
        raise ValueError("--start must precede --end")
    start_ms = (args.start - EPOCH) // MILLISECOND
    end_ms = (args.end - EPOCH) // MILLISECOND
    validate_time_range(start_ms, end_ms, now_ms=now_ms)

    initialize()
    with connect() as db:
        if db.execute("SELECT 1 FROM qbt_projects WHERE id = %s", (args.project,)).fetchone() is None:
            raise HTTPException(404, "Unknown project")

    adapter = BinanceSpotKlines()
    candles = adapter.fetch(args.symbol, args.interval, start_ms, end_ms, now_ms=now_ms)
    if not candles:
        raise ImportFailed("Binance returned no candles in the requested range")
    content = to_csv(candles)
    if len(content) > MAX_DATASET_BYTES:
        raise HTTPException(413, "Dataset exceeds 8 MiB")
    source = {
        "adapter": adapter.id,
        "adapter_version": adapter.version,
        "symbol": args.symbol,
        "interval": args.interval,
        "request_start": args.start.isoformat().replace("+00:00", "Z"),
        "request_end": args.end.isoformat().replace("+00:00", "Z"),
        "first": iso_timestamp(candles[0].open_time_ms),
        "last": iso_timestamp(candles[-1].open_time_ms),
        "rows": len(candles),
        "sha256": hashlib.sha256(content).hexdigest(),
    }

    from api import store_dataset

    quotas = project_quotas(access_mode())
    return store_dataset(args.project, content, "csv", args.dataset_symbol, args.quote_currency, quotas,
                         source=source)


def main(argv=None, *, now_ms=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="Download and store an hourly snapshot")
    importer.add_argument("--project", required=True, type=UUID)
    importer.add_argument("--symbol", required=True)
    importer.add_argument("--interval", required=True)
    importer.add_argument("--start", required=True, type=request_time)
    importer.add_argument("--end", required=True, type=request_time)
    importer.add_argument("--dataset-symbol", required=True)
    importer.add_argument("--quote-currency", required=True)
    args = parser.parse_args(argv)
    if args.start >= args.end:
        importer.error("--start must precede --end")
    try:
        result = import_snapshot(args, now_ms=now_ms)
    except (ImportFailed, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except HTTPException as exc:
        parser.exit(1, f"{exc.detail}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
