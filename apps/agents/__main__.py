"""Command line entry point for the offline paper agent."""

import argparse
import csv
import sys
from pathlib import Path

from .paper import ScriptedProvider, Settings, load_json, read_bars, replay_paper, run_paper


def main() -> None:
    parser = argparse.ArgumentParser(description="Run or replay an offline paper-trading agent")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run a scripted decision provider and emit canonical JSONL")
    run.add_argument("--bars", type=Path, required=True)
    run.add_argument("--decisions", type=Path, required=True)
    run.add_argument("--symbol", required=True)
    run.add_argument("--cash", default="1000")
    run.add_argument("--max-weight", default="0.5")
    replay = commands.add_parser("replay", help="recalculate and verify a journal without calling a model")
    replay.add_argument("--bars", type=Path, required=True)
    replay.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args()
    try:
        bars, data_sha = read_bars(args.bars)
        if args.command == "run":
            settings = Settings.from_values(args.symbol, args.cash, args.max_weight)
            decisions = load_json(args.decisions.read_text(encoding="utf-8"))
            journal = run_paper(bars, data_sha, settings, ScriptedProvider.from_values(decisions, len(bars)))
        else:
            journal = replay_paper(bars, data_sha, args.journal.read_bytes())
        sys.stdout.buffer.write(journal)
    except (OSError, ValueError, csv.Error, ArithmeticError) as error:
        parser.exit(2, f"agents: {error}\n")


if __name__ == "__main__":
    main()
