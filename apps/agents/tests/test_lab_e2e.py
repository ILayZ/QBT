"""Exercise the documented Agent Lab CLI on the bundled fixture."""

import json
import subprocess
import sys
import tempfile
import unittest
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
            g = json.loads(gate.read_bytes())
            self.assertFalse(g["automatic_promotion"])
            self.assertEqual(len(g["holdouts"]), 2)
            rendered = report.read_text(encoding="utf-8").lower()
            self.assertIn("agent lab", rendered)
            self.assertIn("holdout", rendered)
            for forbidden in ('<script', 'src="http', 'href="http', '@import'):
                self.assertNotIn(forbidden, rendered)
