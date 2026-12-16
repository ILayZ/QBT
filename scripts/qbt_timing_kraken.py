"""Reproduce the exact holdout CSV from a saved public Kraken OHLC response."""
import argparse
import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path

from scripts import qbt_timing_collect as collect

SOURCE = "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60&since=1794873600"
START = 1794873600
END = START + 576 * 3600


def normalize(data):
    response = json.loads(data)
    if response["error"] or set(response["result"]) != {"XXBTZUSD", "last"}:
        raise ValueError("expected Kraken spot XBT/USD OHLC response")
    source_rows = response["result"]["XXBTZUSD"]
    if not source_rows or source_rows[-1][0] < END:
        raise ValueError("source does not prove that the window's final candle is closed")
    rows = [row for row in source_rows if START <= row[0] < END]
    if [row[0] for row in rows] != list(range(START, END, 3600)):
        raise ValueError("window is missing or non-contiguous")
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["bar_open", "open", "close"])
    for row in rows:
        utc = datetime.fromtimestamp(row[0], timezone.utc)
        writer.writerow([utc.strftime("%Y-%m-%dT%H:%M:%SZ"), row[1], row[4]])
    return collect.approved_csv(out.getvalue().encode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=f"Source: {SOURCE}")
    parser.add_argument("kraken_json", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = normalize(args.kraken_json.read_bytes())
    with args.output.open("xb") as f:
        f.write(data)
    print(f"Verified CSV SHA-256: {collect.CANDLES}")


if __name__ == "__main__":
    main()
