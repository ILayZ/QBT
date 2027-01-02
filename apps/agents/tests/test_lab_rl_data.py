import runpy
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab import compare
from apps.agents.lab_prereg import canonical, digest, file_digest, timestamp
from apps.agents.lab_rl_data import HOUR, bars_csv, build, ingest, load_valuation_only, observations, utc
from apps.agents.lab_rl_protocol import VALUATION_VERSION, protocol_digest
from apps.agents.paper import MAX_BARS, load_json, read_bars

GENERATOR = Path(__file__).resolve().parents[1] / "examples" / "agent-lab" / "make_rl_history.py"


class DatasetTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        demo = self.root / "demo"
        runpy.run_path(str(GENERATOR))["generate"](demo)
        self.plan = load_json((demo / "plan.json").read_text())
        self.source = load_json((demo / "source.json").read_text())
        self.raw = (demo / "bars.csv").read_bytes()

    def prepare(self, name):
        return build(self.raw, self.source, self.root / name, self.plan, protocol_digest(self.plan))

    def test_import(self):
        altered = self.raw.replace(b"10000,", b"10000.0,").replace(b"\n", b"\r\n")
        bars, manifest = ingest(altered, self.source)
        self.assertEqual(bars_csv(bars), self.raw)
        self.assertEqual(manifest["source_sha256"], digest(altered))
        self.assertEqual(manifest["bars_sha256"], digest(self.raw))
        self.assertEqual(manifest["end_exclusive"], self.source["as_of"])
        returns = observations(bars)
        self.assertEqual(len(returns), 288)
        self.assertAlmostEqual(returns[0][0], 10025 / 10024 - 1)
        self.assertAlmostEqual(returns[0][1], 10025 / 10001 - 1)
        self.assertAlmostEqual(returns[0][3], 10025 / 10024 - 1)
        self.assertGreater(returns[0][2], 0)

    def test_reject_bad_inputs(self):
        head, first, second, third = self.raw.splitlines()[:4]
        for rows, reason in [
            ([first, first], "duplicate"), ([second, first], "unordered"), ([first, third], "missing hour"),
            ([first.replace(b"00:00Z", b"15:00Z")], "full UTC hour"), ([first[:-6]], "three columns"),
            ([first.replace(b"10001", b"0")], "positive"), ([first.replace(b"10001", b"NaN")], "decimal"),
            ([first.replace(b"Z", b"+01:00")], "invalid UTC"),
        ]:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, reason):
                ingest(b"\n".join([head, *rows]), self.source)
        for override in ({"symbol": "BTC/USDT"}, {"rights": ""}, {"as_of": "2024-01-13T23:59:59Z"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                ingest(self.raw, self.source | override)

    def test_fold_clock_and_replay(self):
        report = self.prepare("run")
        self.assertEqual(report, self.prepare("repeat"))
        self.assertEqual(report["folds"][0]["test"]["end_exclusive"], report["folds"][1]["test"]["start"])
        for i, fold in enumerate(report["folds"]):
            self.assertEqual(fold["fit"]["n"], 192 + i * 36)
            for name in ("train", "validation", "test"):
                entry = fold[name]
                path = self.root / "run" / f"fold-{i}" / name
                bars, sha = read_bars(path / "bars.csv")
                self.assertEqual(sha, entry["bars_sha256"])
                self.assertEqual(file_digest(path / "features.csv"), entry["features_sha256"])
                self.assertEqual(entry["reset"], {"start_bar": 0, "queue": [], "first": "defer"})
                spec = dict(self.plan["lab"], agent_actions=["defer"] * len(bars))
                comparison = compare(bars, sha, spec)
                self.assertEqual(len(comparison["schedule"]), entry["eligible_tranches"])
                self.assertEqual(comparison["schedule"][0], {"bar": 0, "due_bar": 3})
                self.assertLess(comparison["schedule"][-1]["due_bar"], len(bars))
                self.assertEqual(entry["excluded_proposal_rows"], 2)

    def test_valuation_only_marks_are_pinned_and_non_executable(self):
        def mark_at(hour, *, carry=True):
            rows = self.raw.splitlines()
            index = hour + 1
            date, _, _ = rows[index].split(b",")
            if carry:
                close = rows[index - 1].split(b",")[2]
                rows[index] = b",".join([date, close, close])
            raw = b"\n".join(rows) + b"\n"
            sidecar = canonical([date.decode()])
            plan = dict(self.plan, version=VALUATION_VERSION, bars_sha256=digest(raw),
                        valuation_only_sha256=digest(sidecar))
            return raw, plan, sidecar

        raw, plan, sidecar = mark_at(245)
        target = self.root / "v2"
        report = build(raw, self.source, target, plan, protocol_digest(plan), valuation_raw=sidecar)
        markers = load_valuation_only(plan, report, target)
        bars, sha = read_bars(target / "fold-0/test/bars.csv")
        spec = dict(plan["lab"], agent_actions=["defer"] * len(bars))
        result = compare(bars, sha, spec, valuation_only=markers)
        for participant in result["participants"].values():
            self.assertTrue(all(event["timestamp"] not in markers for event in participant["events"]
                                if event["event"] == "fill"))
        (target / "valuation-only.json").write_bytes(sidecar + b" ")
        with self.assertRaisesRegex(ValueError, "valuation-only digest mismatch"):
            load_valuation_only(plan, report, target)

        for hour, carry, error in (
            (243, True, "overlaps a valuation-only hour"),
            (245, False, "carry forward the previous close"),
        ):
            raw, plan, sidecar = mark_at(hour, carry=carry)
            with self.subTest(hour=hour, carry=carry), self.assertRaisesRegex(ValueError, error):
                build(raw, self.source, self.root / "rejected", plan, protocol_digest(plan), valuation_raw=sidecar)

    def test_purge_short_tail(self):
        self.plan["folds"][0]["test_end"] = "2024-01-12T03:00:00Z"
        split = self.prepare("run")["folds"][0]["test"]
        self.assertEqual((split["rows"], split["eligible_tranches"], split["excluded_deposits"]), (27, 1, 1))

    def test_future_suffix(self):
        original = self.prepare("original")
        for cutoff in (110, 216, 260):
            lines = self.raw.splitlines()
            for i in range(cutoff + 1, len(lines)):
                lines[i] = lines[i].split(b",")[0] + b",40000,40001"
            changed = b"\n".join(lines) + b"\n"
            plan = dict(self.plan, bars_sha256=digest(changed))
            target = self.root / str(cutoff)
            new = build(changed, self.source, target, plan, protocol_digest(plan))
            if cutoff >= 216:
                self.assertEqual(new["folds"][0]["fit"], original["folds"][0]["fit"])
            for name, start in (("train", 24), ("validation", 216), ("test", 240)):
                rel = Path("fold-0") / name / "features.csv"
                n = 1 + max(0, cutoff - start)
                self.assertEqual((target / rel).read_bytes().splitlines()[:n],
                                 (self.root / "original" / rel).read_bytes().splitlines()[:n])

    def test_reject_invalid_folds(self):
        for i, edit, reason in [
            (0, {"train_start": "2024-01-01T12:00:00Z"}, "warm-up"),
            (0, {"validation_start": "2024-01-09T00:00:00Z"}, "168-hour"),
            (1, {"test_end": "2024-01-14T01:00:00Z"}, "coverage"),
            (1, {"test_start": "2024-01-12T11:00:00Z"}, "disjoint"),
            (1, {"train_start": "2024-01-02T01:00:00Z"}, "expanding"),
        ]:
            previous = self.plan["folds"][i]
            self.plan["folds"][i] = previous | edit
            with self.subTest(edit=edit), self.assertRaisesRegex(ValueError, reason):
                self.prepare("bad")
            self.plan["folds"][i] = previous

    def test_commitments(self):
        with self.assertRaisesRegex(ValueError, "protocol digest"):
            build(self.raw, self.source, self.root / "bad", self.plan, "0" * 64)
        self.plan["bars_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "bars digest"):
            self.prepare("bad")

    def test_history_can_exceed_comparator_limit(self):
        end = timestamp(self.source["as_of"])
        start = end - timedelta(days=730)
        self.raw = ("timestamp,open,close\n" + "".join(
            f"{utc(start + i * HOUR)},100,100\n" for i in range(730 * 24)
        )).encode()
        self.plan["bars_sha256"] = digest(self.raw)
        for fold in self.plan["folds"]:
            fold["train_start"] = utc(start + 24 * HOUR)
        first = self.prepare("long")["folds"][0]
        self.assertGreater(first["train"]["rows"], MAX_BARS)
        self.assertEqual(first["fit"]["scale"], [1.0] * 4)
        original = self.plan["folds"][0]["validation_start"]
        self.plan["folds"][0]["validation_start"] = utc(start + 300 * HOUR)
        with self.assertRaisesRegex(ValueError, "validation slice exceeds"):
            self.prepare("invalid")
        self.plan["folds"][0]["validation_start"] = original
        self.plan["folds"] = [dict(self.plan["folds"][0], test_end=utc(end + MAX_BARS * HOUR))]
        with self.assertRaisesRegex(ValueError, "comparator capacity"):
            self.prepare("invalid")
