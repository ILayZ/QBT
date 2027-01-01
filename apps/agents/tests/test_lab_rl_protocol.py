import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab import compare, contribution_schedule
from apps.agents.lab_rl_protocol import protocol_digest, verify
from apps.agents.paper import load_json, read_bars

ROOT = Path(__file__).resolve().parents[1] / "examples" / "agent-lab"
BARS = ROOT / "rl-bars.csv"
LOCK = "497f403a44a386802d58de44fd5935f8a6d3b78a2f7ed79e36aac615c43b351b"


def fixture():
    return load_json((ROOT / "rl-protocol.json").read_text())


class TestProtocol(unittest.TestCase):
    def test_digest(self):
        spec = fixture()
        verify(spec, LOCK, BARS)
        self.assertEqual(protocol_digest(dict(reversed(list(spec.items())))), LOCK)
        with TemporaryDirectory() as folder:
            bars = Path(folder) / "changed.csv"
            bars.write_bytes(BARS.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "bars digest"):
                verify(spec, LOCK, bars)

    def test_drift(self):
        for path, value in [
            (("lab", "fee_fraction"), "0.002"),
            (("clock", "apply_lag"), 0),
            (("folds", 0, "test_end"), "2024-01-01T13:00:00Z"),
            (("search", "seeds", 0), 22),
            (("analysis", "minimum_relative_bps"), 4),
        ]:
            with self.subTest(path=path):
                spec = fixture()
                obj = spec
                for key in path[:-1]:
                    obj = obj[key]
                obj[path[-1]] = value
                with self.assertRaises(ValueError):
                    verify(spec, LOCK, BARS)

    def test_invalid_fresh_plans(self):
        for edit in [
            lambda s: s.update(extra=True),
            lambda s: s["clock"].update(apply_lag=True),
            lambda s: s["search"].update(seeds=[1, 2, 3, 4, 4]),
            lambda s: s["search"].update(trials_per_algorithm_per_fold=6),
            lambda s: s["lab"].update(agent_actions=[]),
            lambda s: s["lab"].update(slippage_fraction="1"),
            lambda s: s["folds"].append(s["folds"][0]),
            lambda s: s["folds"][0].update(test_start="2024-01-01T08:30:00Z"),
            lambda s: s["folds"][0].update(test_end="2024-01-01T11:00:00Z"),
        ]:
            spec = fixture()
            edit(spec)
            with self.assertRaises(ValueError):
                protocol_digest(spec)

    def test_hand_calculated_clock(self):
        spec = fixture()["lab"]
        bars, sha = read_bars(BARS)
        for action, expected in [("buy", 2), ("defer", 3)]:
            decisions = ["defer"] + [action] * (len(bars) - 1)
            report = compare(bars, sha, dict(spec, agent_actions=decisions))
            policies = report["participants"]
            for name, bar in [("dca", 1), ("agent", expected), ("rule", 3)]:
                fills = [e for e in policies[name]["events"] if e["event"] == "fill"]
                self.assertEqual([(e["bar"], e["quantity"]) for e in fills], [(bar, "0.00998501")])
            self.assertEqual(policies["agent"]["metrics"]["forced"], int(action == "defer"))
        self.assertEqual(len(contribution_schedule(27, spec, 0)), 1)
        self.assertEqual(len(contribution_schedule(28, spec, 0)), 2)
