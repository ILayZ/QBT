"""Synthetic, no-service forward export and raw policy pairing fixtures."""

import io
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab import verify_report
from apps.agents.lab_forward import export, record, register
from apps.agents.lab_prereg import canonical, digest, timestamp
from apps.agents.lab_rl_data import HOUR, bars_csv, utc
from apps.agents.lab_rl_pair import pair
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.paper import load_json, read_bars

SPEC = Path(__file__).resolve().parents[1] / "examples" / "agent-lab" / "rl-protocol.json"


def fixture(root: Path, first=24):
    root.mkdir(parents=True)
    spec = load_json(SPEC.read_text())
    start = timestamp("2030-01-01T00:00:00Z")
    identity = {"feed_id": "fixture:btc", "model_id": "fixture:v1", "prompt_sha256": "a" * 64}
    plan = {
        **identity, "version": 1, "engine_git_sha": "b" * 40, "start": utc(start),
        "end": utc(start + 72 * HOUR), "bar_seconds": 3600,
        "gate": {
            "version": 1, "lab_spec": spec["lab"], "train": [0, first], "holdouts": [[first, 48], [48, 72]],
            "thresholds": {"min_bars": 4, "min_return_advantage": "0.01", "min_drawdown_reduction": "0.01",
                           "max_return_shortfall": "0.01"},
        },
    }
    with TemporaryDirectory() as tmp:
        journal = Path(tmp) / "fixture.sqlite3"
        register(journal, plan, clock=lambda: start - HOUR)
        for i in range(72):
            t = start + i * HOUR
            raw = {**identity, "bar_open": utc(t), "open": str(99 + i), "close": str(100 + i),
                   "proposal": "buy", "cost_usd": "0"}
            record(journal, raw, clock=lambda at=t: at + HOUR)
        with zipfile.ZipFile(io.BytesIO(export(journal))) as archive:
            for name in ("comparison-spec.json", "shadow-spec.json", "bars.csv", "evidence.json"):
                (root / name).write_bytes(archive.read(name))
    evidence = load_json((root / "evidence.json").read_text())
    bars = read_bars(root / "bars.csv")[0][first:48]
    policy = {
        "version": "qbt-rl-proposals-v1", "split": "forward", "fold": 0, "feed_id": identity["feed_id"],
        "symbol": "BTC/USD", "algorithm": "finrl-ppo", "seed": 1, "checkpoint_sha256": "c" * 64,
        "protocol_sha256": protocol_digest(spec), "bars_sha256": digest(bars_csv(bars)),
        "features_sha256": "d" * 64, "training_end_exclusive": spec["folds"][0]["validation_start"],
        "rows": [{"timestamp": b.time, "proposal": "defer" if i == 0 else "buy",
                  "applied_bar": i + 1 if i + 1 < len(bars) else None} for i, b in enumerate(bars)],
    }
    pins = {
        "registration_sha256": evidence["registration_sha256"], "journal_head_sha256": evidence["journal_head_sha256"],
        "rl_sha256": digest(canonical(policy)), "protocol_sha256": protocol_digest(spec), "holdout": 0,
    }
    for name, value in (("rl", policy), ("protocol", spec), ("pins", pins)):
        (root / f"{name}.json").write_bytes(canonical(value))


class PairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.folder = Path(cls.tmp.name) / "forward"
        fixture(cls.folder)

    def setUp(self):
        self.spec, self.rl, self.pins = (self.get(k) for k in ("protocol", "rl", "pins"))

    def get(self, name):
        return load_json((self.folder / f"{name}.json").read_text())

    def run_pair(self):
        return pair(self.folder, canonical(self.rl), self.spec, self.pins)

    def test_exactly_one_shift_and_replay(self):
        files = self.run_pair()
        self.assertEqual(files, self.run_pair())
        out = Path(self.tmp.name) / "window.csv"
        out.write_bytes(files["bars.csv"])
        bars, sha = read_bars(out)
        for name, slot in (("llm.json", 2), ("rl.json", 3)):
            verify_report(bars, sha, files[name])
            result = load_json(files[name].decode())
            self.assertEqual(result["dataset"]["start_bar"], 24)
            self.assertEqual(result["spec"]["agent_actions"][0], "defer")
            fills = [e["bar"] for e in result["participants"]["agent"]["events"] if e["event"] == "fill"]
            self.assertEqual(fills, [slot])
        coverage = load_json(files["coverage.json"].decode())
        self.assertEqual(coverage["matched_slots"], 24)
        self.assertEqual(coverage["eligible_tranches"], 1)
        self.assertIsNone(coverage["observations"][-1]["applied_bar"])
        self.assertIn("insufficient complete blocks", coverage["exclusions"])
        self.assertIsNone(coverage["winner"])

    def test_invalid_export_even_if_rehashed(self):
        for edit in [
            lambda r: r.update(feed_id="stale"),
            lambda r: r.update(training_end_exclusive="2031-01-01T00:00:00Z"),
            lambda r: r.update(bars_sha256="0" * 64),
            lambda r: r["rows"][0].update(applied_bar=2),
            lambda r: r["rows"][0].update(applied_bar=True),
            lambda r: r["rows"][0].update(timestamp=r["rows"][1]["timestamp"]),
            lambda r: r["rows"].pop(),
            lambda r: r["rows"].append(r["rows"][0]),
            lambda r: r["rows"][1].update(proposal="hold"),
            lambda r: r.update(split="test"),
        ]:
            self.rl = self.get("rl")
            edit(self.rl)
            self.pins["rl_sha256"] = digest(canonical(self.rl))
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.run_pair()

    def test_wrong_forward_stream(self):
        for name, edit in [
            ("comparison-spec", lambda s: s["agent_actions"].__setitem__(24, "buy")),
            ("shadow-spec", lambda s: s["lab_spec"]["agent_actions"].__setitem__(25, "defer")),
            ("evidence", lambda e: e["rows"][24].update(proposal="defer")),
            ("evidence", lambda e: e["rows"].pop()),
            ("evidence", lambda e: e["plan"].update(prompt_sha256="e" * 64)),
            ("evidence", lambda e: e.update(application_delay_bars=2)),
            ("evidence", lambda e: e["rows"][0]["observation"].update(feed_id="stale")),
        ]:
            path = self.folder / f"{name}.json"
            before = path.read_bytes()
            data = self.get(name)
            edit(data)
            try:
                path.write_bytes(canonical(data))
                with self.subTest(edit=edit), self.assertRaises(ValueError):
                    self.run_pair()
            finally:
                path.write_bytes(before)

    def test_differing_costs_and_pins(self):
        self.spec["lab"]["fee_fraction"] = "0.02"
        self.pins["protocol_sha256"] = protocol_digest(self.spec)
        with self.assertRaisesRegex(ValueError, "costs differ"):
            self.run_pair()
        self.spec, self.pins = self.get("protocol"), self.get("pins")
        self.rl["rows"][0]["proposal"] = "buy"
        with self.assertRaisesRegex(ValueError, "raw RL digest"):
            self.run_pair()

    def test_non_aligned_absolute_phase(self):
        folder = Path(self.tmp.name) / "misaligned"
        fixture(folder, first=16)
        pins = load_json((folder / "pins.json").read_text())
        with self.assertRaisesRegex(ValueError, "funding phase"):
            pair(folder, (folder / "rl.json").read_bytes(), self.spec, pins)

    def test_cli_exclusion_only(self):
        out = Path(self.tmp.name) / "excluded"
        result = subprocess.run([
            sys.executable, "-m", "apps.agents.lab_rl_pair", "--forward", self.folder, "--out", out,
            "--rl", self.folder / "pins.json", "--pins", self.folder / "pins.json",
            "--protocol", self.folder / "protocol.json",
        ], capture_output=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(list(out.iterdir()), [out / "coverage.json"])
        self.assertEqual(load_json((out / "coverage.json").read_text())["status"], "excluded")
