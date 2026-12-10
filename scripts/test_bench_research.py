import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path

from bench import POSIX_RSS, run_timed
from bench_research import Case, json_bytes, outputs, parity, sell_fixture, summarize, workloads


class ResearchBenchmarkTests(unittest.TestCase):
    def test_workloads_are_reproducible_in_independent_directories(self):
        with tempfile.TemporaryDirectory() as left, tempfile.TemporaryDirectory() as right:
            cases, first = workloads(Path(left), 120, 24, 3, 5)
            _, second = workloads(Path(right), 120, 24, 3, 5)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 8)
        self.assertEqual({case.name: case.bar_visits for case in cases},
                         {"load_history": 120, "long_history": 120,
                          "fifo_partial_sells": 120, "wide_portfolio": 72, "search": 12_000})

    def test_sell_fixture_has_thin_opens_after_three_entry_signals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fifo.csv"
            sell_fixture(path, 24)
            with path.open(newline="") as stream:
                bars = list(csv.DictReader(stream))
        self.assertEqual(len(bars), 24)
        self.assertEqual([int(b["close"]) for b in bars[:4]], [101, 101, 101, 99])
        self.assertEqual([int(b["volume"]) for b in bars[1:7]], [4, 4, 4, 1, 1, 1])
        self.assertEqual(bars[12]["timestamp"], "2020-01-01T12:00:00Z")

    def test_fifo_guard_requires_two_partial_sells_per_complete_cycle(self):
        # 25 bars contain two complete cycles; the final bar has no next open.
        case = Case("fifo_partial_sells", (), ("orders.csv",), 25)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            artifact = path / "orders.csv"
            artifact.write_text("side,status\n" + "sell,partial\n" * 3)
            with self.assertRaisesRegex(ValueError, "at least 4 partial sells, saw 3"):
                outputs(case, path, b"")
            with artifact.open("a") as out:
                out.write("sell,partial\nsell,filled\nbuy,partial\n")
            _, _, proof = outputs(case, path, b"")
        self.assertEqual(proof, {"partial_sell_rows": 4, "minimum_partial_sell_rows": 4})

    def test_search_comparison_ignores_only_binary_fingerprint(self):
        case = Case("search", (), ("search.json",), 120, 1)
        result = {"executable_xxh3_128": "first", "best": 1,
                  "trials": [{"score": 1, "error": None, "metrics": {}}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            artifact = path / "search.json"
            artifact.write_bytes(json_bytes(result))
            raw, semantic, _ = outputs(case, path, b"")
            artifact.write_bytes(json_bytes({**result, "executable_xxh3_128": "second"}))
            other_raw, other_semantic, _ = outputs(case, path, b"")
            self.assertNotEqual(raw, other_raw)
            self.assertEqual(semantic, other_semantic)
            artifact.write_bytes(json_bytes({**result, "best": 2}))
            _, changed, _ = outputs(case, path, b"")
            self.assertNotEqual(semantic, changed)
            artifact.write_bytes(json_bytes({**result, "trials": []}))
            with self.assertRaisesRegex(ValueError, "incomplete grid"):
                outputs(case, path, b"")

    def test_probe_preserves_command_exit_and_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            result = run_timed(
                [sys.executable, "-I", "-S", "-c",
                 "import os, sys; print(os.getcwd()); print('error', file=sys.stderr); sys.exit(7)"],
                os.environ, path, cwd=path,
            )
        self.assertEqual(result["returncode"], 7)
        self.assertEqual(Path(os.fsdecode(result["stdout"]).strip()).resolve(), path.resolve())
        self.assertEqual(result["stderr"].strip(), "error")
        self.assertGreater(result["seconds"], 0)
        if POSIX_RSS:
            self.assertGreater(result["peak"], 0)
            self.assertGreaterEqual(result["cpu_seconds"], 0)
        else:
            self.assertIsNone(result["peak"])
            self.assertIsNone(result["cpu_seconds"])

    def test_nearest_rank_p95_and_parity(self):
        self.assertEqual(summarize(list(range(1, 21)))["p95_nearest_rank"], 19)
        metadata = {"fixture_sha256": {"fixture": "abc"}, "workload": {"bars": 120}}
        row = {"id": "test", "workers": 2, "semantic_sha256": {"result": "abc"}}
        lhs = {"version": 1, "metadata": metadata, "cases": [row]}
        self.assertEqual(parity(lhs, lhs), [])
        rhs = {**lhs, "cases": [{**row, "semantic_sha256": {"result": "def"}}]}
        self.assertEqual(parity(lhs, rhs), ["test/2"])
        with self.assertRaisesRegex(ValueError, "different workload"):
            parity(lhs, {**rhs, "metadata": {**metadata, "workload": {}}})
        with self.assertRaisesRegex(ValueError, "different scenarios"):
            parity(lhs, {**rhs, "cases": []})


if __name__ == "__main__":
    unittest.main()
