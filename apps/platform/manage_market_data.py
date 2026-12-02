"""Import historical Binance spot candles into a QBT project."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException

from market_data import BinanceSpotKlines, EPOCH, ImportFailed, MILLISECOND, iso_timestamp, to_csv
from projects import access_mode
from shared import connect, initialize, project_quotas


def request_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Provide an ISO 8601 timestamp") from exc
    if timestamp.tzinfo is None or timestamp.microsecond % 1000:
        raise argparse.ArgumentTypeError("Provide a timezone and use millisecond precision or coarser")
    return timestamp.astimezone(UTC)


def import_snapshot(args):
    adapter = BinanceSpotKlines()
    start_ms = (args.start - EPOCH) // MILLISECOND
    end_ms = (args.end - EPOCH) // MILLISECOND
    candles = adapter.fetch(args.symbol, args.interval, start_ms, end_ms)
    if not candles:
        raise ImportFailed("Binance returned no candles in the requested range")
    content = to_csv(candles)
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

    initialize()
    with connect() as db:
        if db.execute("SELECT 1 FROM qbt_projects WHERE id = %s", (args.project,)).fetchone() is None:
            raise HTTPException(404, "Unknown project")
    quotas = project_quotas(access_mode())
    return store_dataset(args.project, content, "csv", args.dataset_symbol, args.quote_currency, quotas,
                         source=source)


def main(argv=None):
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
        result = import_snapshot(args)
    except (ImportFailed, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except HTTPException as exc:
        parser.exit(1, f"{exc.detail}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
