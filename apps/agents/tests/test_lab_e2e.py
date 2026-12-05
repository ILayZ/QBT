"""Exercise the documented Agent Lab CLI on the bundled fixture."""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIXTURE = Path("apps/agents/examples/agent-lab")


class AgentLabEndToEnd(unittest.TestCase):
    def test_compare_gate_and_offline_report(self):
        def run(module, *args):
            result = subprocess.run(
                [sys.executable, "-m", "apps.agents." + module, *map(str, args)],
                capture_output=True, check=True,
            )
            return result.stdout

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            bars = FIXTURE / "bars.csv"
            comparison, gate, report = (folder / f for f in ("compare.json", "gate.json", "report.html"))
            comparison.write_bytes(run(
                "lab", "run", "--bars", bars, "--spec", FIXTURE / "comparison-spec.json",
            ))
            self.assertEqual(
                comparison.read_bytes(), run("lab", "replay", "--bars", bars, "--report", comparison),
            )
            gate.write_bytes(run("lab_gate", "run", "--bars", bars, "--spec", FIXTURE / "shadow-spec.json"))
            run("lab_gate", "verify", "--bars", bars, "--report", gate)
            run("lab_report", "--comparison", comparison, "--gate", gate, "--output", report)

            c = json.loads(comparison.read_bytes())
            self.assertEqual(set(c["participants"]), {"agent", "dca", "rule"})
            funding = {x["metrics"]["contributed"] for x in c["participants"].values()}
            self.assertEqual(len(funding), 1)
            recorded = c["participants"]["agent"]["events"]
            actions = {e["bar"]: e["proposal"] for e in recorded if e["event"] in ("proposal", "decision")}
            self.assertEqual([actions[i] for i in range(c["dataset"]["bars"])], c["spec"]["agent_actions"])
            self.assertTrue(any(
                e["bar"] == 29 and e["outcome"] == "idle" for e in recorded if e["event"] == "proposal"
            ))
            g = json.loads(gate.read_bytes())
            self.assertFalse(g["automatic_promotion"])
            self.assertEqual(len(g["holdouts"]), 2)
            rendered = report.read_text(encoding="utf-8").lower()
            self.assertIn("agent lab", rendered)
            self.assertIn("holdout", rendered)
            self.assertIn("training scores [0, 10)", rendered)
            self.assertIn("independently funded account", rendered)
            self.assertIn("outcome: <code>idle</code>", rendered)
            alternate = json.loads((FIXTURE / "shadow-spec.json").read_text())
            alternate["train"] = [1, 9]
            alternate["holdouts"] = [[10, 19], [21, 29]]
            alternate["thresholds"]["min_bars"] = 8
            settings = folder / "alternate.json"
            settings.write_text(json.dumps(alternate))
            gate.write_bytes(run("lab_gate", "run", "--bars", bars, "--spec", settings))
            self.assertEqual(json.loads(gate.read_bytes())["uncovered_ranges"], [[0, 1], [9, 10], [19, 21], [29, 30]])
            gapped_html = run("lab_report", "--comparison", comparison, "--gate", gate).decode()
            self.assertIn("Bars not evaluated by the gate:</strong> [0, 1), [9, 10), [19, 21), [29, 30)", gapped_html)
            for forbidden in ('<script', 'src="http', 'href="http', '@import'):
                self.assertNotIn(forbidden, rendered)

    def test_comparison_with_many_valid_deferrals_can_render(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            bars, settings, comparison, report = (
                folder / name for name in ("bars.csv", "spec.json", "comparison.json", "report.html")
            )
            start = datetime(2026, 1, 1, tzinfo=timezone.utc)
            count = 8000
            bars.write_text("timestamp,open,close\n" + "".join(
                f"{(start + timedelta(hours=i)).isoformat()},10,10\n" for i in range(count)
            ))
            spec = json.loads((FIXTURE / "comparison-spec.json").read_text())
            spec.update(every_bars=1, max_deferral_bars=5, agent_actions=["defer"] * count)
            settings.write_text(json.dumps(spec))
            with comparison.open("wb") as file:
                subprocess.run(
                    [sys.executable, "-m", "apps.agents.lab", "run",
                     "--bars", bars, "--spec", settings], stdout=file, check=True,
                )
            artifact = json.loads(comparison.read_bytes())
            self.assertGreater(len(artifact["participants"]["agent"]["events"]), 55_000)
            del artifact
            subprocess.run(
                [sys.executable, "-m", "apps.agents.lab_report",
                 "--comparison", comparison, "--output", report], check=True,
            )
            with report.open(encoding="utf-8") as file:
                self.assertIn("Agent Lab", file.read(4096))
            self.assertGreater(report.stat().st_size, 4096)

    def test_oversized_inputs_exit_without_an_artifact(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "oversize"
            path.touch()
            with path.open("wb") as file:
                file.truncate(3 * 1024 * 1024)
            for module in ("lab", "lab_gate"):
                result = subprocess.run(
                    [sys.executable, "-m", f"apps.agents.{module}", "run",
                     "--bars", FIXTURE / "bars.csv", "--spec", path], capture_output=True,
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
                self.assertIn(b"file size limit", result.stderr)
