import csv
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

SCRIPT = pathlib.Path(__file__).with_name("qbt_timing_replay.py")

class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.path = self.root / "bars.csv"
        self.rows = []
        start = datetime(2026,1,1,tzinfo=timezone.utc)
        for i in range(244):
            price = "100"
            c = "99.5" if i % 6 == 5 else price
            if i % 6 == 1:
                price = "101" if (i // 6) % 2 else "99"
                c = price
            self.rows.append([(start+timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),price,c])
        self.save()
    def save(self):
        with self.path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["bar_open","open","close"])
            w.writerows(self.rows)
    def run_cli(self, verb, *extra, ok=True):
        p = subprocess.run(
            [sys.executable, str(SCRIPT), verb, str(self.path), *map(str, extra)], capture_output=True, text=True,
        )
        if ok:
            self.assertEqual(p.returncode,0,p.stderr)
            return json.loads(p.stdout)
        self.assertNotEqual(p.returncode,0)
        return p.stderr
    def write_choices(self, packet, action):
        choices = {e["id"]:action(i) for i,e in enumerate(packet["observations"])}
        path = self.root / "choices.json"
        path.write_text(json.dumps({"freeze_sha256":packet["freeze_sha256"],"decisions":choices}))
        return path
    def test_baselines_and_candidate(self):
        baseline = self.run_cli("replay")
        freeze = self.run_cli("freeze")
        self.assertEqual(baseline["events"],40)
        self.assertEqual(baseline["freeze_sha256"],freeze["freeze_sha256"])
        self.assertEqual(baseline["mean_net_return_bps"]["always_buy"],"-29.955052")
        path = self.write_choices(freeze,lambda i:"buy")
        same = self.run_cli("replay","--decisions",path)
        self.assertEqual(same["candidate_advantage_bps"]["always_buy"],"0.000000")
        self.assertFalse(same["descriptive_gate"])
        path = self.write_choices(freeze,lambda i:"wait" if i%2 else "buy")
        positive_control = self.run_cli("replay","--decisions",path)
        self.assertTrue(positive_control["descriptive_gate"])
        print("Synthetic positive control:",positive_control)
    def test_cutoff_accepts_exact_dip_but_not_just_above(self):
        self.rows[5][2] = "99.51"
        self.save()
        freeze = self.run_cli("freeze")
        ids = {x["id"] for x in freeze["observations"]}
        self.assertNotIn(self.rows[5][0], ids)
        self.assertIn(self.rows[11][0], ids)
        self.assertEqual(len(ids), 39)

    def test_exit_uses_third_open_not_second_close(self):
        self.rows[8][1:] = ["102", "102"]
        self.save()
        baseline = self.run_cli("replay")["mean_net_return_bps"]
        self.assertEqual(baseline["always_buy"], "-24.970030")
        self.assertEqual(baseline["always_wait"], "-24.022282")

    def test_gate_requires_advantage_over_both_baselines(self):
        for i in range(7, len(self.rows), 6):
            self.rows[i][1:] = ["99", "99"]
        self.save()
        freeze = self.run_cli("freeze")
        path = self.write_choices(freeze, lambda _: "wait")
        score = self.run_cli("replay", "--decisions", path)
        self.assertGreater(float(score["candidate_advantage_bps"]["always_buy"]), 5)
        self.assertEqual(score["candidate_advantage_bps"]["always_wait"], "0.000000")
        self.assertFalse(score["descriptive_gate"])

    def test_observation_has_no_future_bars(self):
        before = self.run_cli("freeze")
        event = before["observations"][0]
        self.assertEqual(len(event["closed_bars"]),6)
        self.assertEqual(event["closed_bars"][-1]["bar_open"],event["id"])
        self.rows[6][1:]=["111","111"]
        self.save()
        after = self.run_cli("freeze")
        self.assertEqual(after["observations"][0],event)
        self.assertNotEqual(before["freeze_sha256"],after["freeze_sha256"])
    def test_reject_stale_decisions(self):
        path = self.write_choices(self.run_cli("freeze"),lambda i:"buy")
        self.rows[6][1:]=["111","111"]
        self.save()
        self.assertIn("not bound",self.run_cli("replay","--decisions",path,ok=False))
    def test_reject_missing_decisions(self):
        path = self.write_choices(self.run_cli("freeze"),lambda i:"buy")
        j = json.loads(path.read_text())
        j["decisions"].pop(next(iter(j["decisions"])))
        path.write_text(json.dumps(j))
        self.assertIn("exactly one",self.run_cli("replay","--decisions",path,ok=False))
    def test_reject_candle_gap(self):
        self.rows.pop(2)
        self.save()
        self.assertIn("contiguous",self.run_cli("freeze",ok=False))

if __name__ == "__main__":
    unittest.main()
