import argparse
from pathlib import Path

from qbt_client import Client

ROOT = Path(__file__).resolve().parents[3]
ARTIFACTS = ("report.html", "orders.csv", "manifest.json")


def main():
    parser = argparse.ArgumentParser(description="Compare QBT strategies on sample BTC data")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--out", type=Path, default=Path("out"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with Client(args.base_url) as client:
        dataset = client.upload_dataset(ROOT / "data/sample_btc_1h.csv",
                                        symbol="BTC", quote_currency="USD")
        run = client.submit_run(dataset["id"], {
            "strategy": "all", "capital": 1800, "order_amount": 10,
            "daily_limit": 10, "min_notional": 1,
        })
        client.wait(run["id"])
        for name in ARTIFACTS:
            client.download_artifact(run["id"], name, args.out / name)
        print(run["id"])


if __name__ == "__main__":
    main()
