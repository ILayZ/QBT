"""Freeze Kraken inputs after exact UTC coverage and provenance are verified."""

import argparse
from pathlib import Path

from apps.agents.lab_prereg import canonical, digest
from apps.agents.lab_rl_data import build, ingest
from apps.agents.lab_rl_protocol import VALUATION_VERSION, protocol_digest
from apps.agents.paper import load_json


START = "2023-01-01T00:00:00Z"
END = "2026-07-01T00:00:00Z"
ROWS = 30648
FOLDS = (
    ("2024-10-01", "2025-01-01", "2025-07-01"),
    ("2025-04-01", "2025-07-01", "2026-01-01"),
    ("2025-10-01", "2026-01-01", "2026-07-01"),
)
TEMPLATE = Path("apps/agents/examples/agent-lab/rl-protocol.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--valuation-only", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raw = args.bars.read_bytes()
    source = load_json(args.source.read_text(encoding="utf-8"))
    try:
        if source.get("venue") != "Kraken":
            raise ValueError("expected Kraken venue")
        _, provenance = ingest(raw, source)
        if (provenance["start"], provenance["end_exclusive"], provenance["rows"]) != (START, END, ROWS):
            raise ValueError("expected the exact Kraken study interval and row count")
        plan = load_json(TEMPLATE.read_text(encoding="utf-8"))
        valuation_raw = args.valuation_only.read_bytes()
        plan["version"] = VALUATION_VERSION
        plan["bars_sha256"] = provenance["bars_sha256"]
        plan["valuation_only_sha256"] = digest(valuation_raw)
        keys = ("train_start", "validation_start", "test_start", "test_end")
        plan["folds"] = [
            dict(zip(keys, (day + "T00:00:00Z" for day in ("2023-01-02", *fold)), strict=True))
            for fold in FOLDS
        ]
        expected = protocol_digest(plan)
        build(raw, source, args.out / "build", plan, expected, valuation_raw=valuation_raw)
        (args.out / "protocol.json").write_bytes(canonical(plan))
        pins = {"protocol": expected, "manifest": digest((args.out / "build/manifest.json").read_bytes())}
        (args.out / "inputs.json").write_bytes(canonical(pins))
        print(canonical(pins).decode("utf-8").strip())
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
