"""Contract and CLI integration tests for the standalone Agent Lab report."""

import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from apps.agents.lab_report import _display_decimal, _read, render_report

DIGEST = "a" * 64
DATES = ["2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z", "2026-01-01T02:00:00Z"]
BASIC_METRICS = {
    "final_equity": "120",
    "max_drawdown": "0.025",
    "mean_exposure": "0.20",
    "fees": "1.25",
    "twr": "0.01",
}


def fixtures():
    spec = {
        "version": 1, "symbol": "BTC/USD", "initial_cash": "100", "contribution": "100",
        "fee_fraction": "0.001", "slippage_fraction": "0.01", "rule_dip_fraction": "0.05",
        "every_bars": 2, "max_deferral_bars": 1, "agent_actions": ["defer"] * len(DATES),
    }
    events = {
        "dca": [
            {"event": "decision", "proposal": "buy", "outcome": "buy"},
            {"event": "fill", "price": "120"},
            {"event": "observation"},
        ],
        "rule": [
            {"event": "decision", "proposal": "defer", "outcome": "defer"},
            {"event": "decision", "proposal": "defer", "outcome": "buy", "reason": "deadline"},
            {"event": "fill", "price": "123"},
        ],
        "agent": [{"event": "decision", "proposal": "buy"}] + [{"event": "observation"}] * 2,
    }
    comparison = {
        "schema_version": 2, "kind": "qbt.agent_lab.comparison", "spec": spec,
        "dataset": {"sha256": DIGEST, "bars": 3, "first": DATES[0], "last": DATES[-1]},
        "participants": {
            name: {"metrics": dict(BASIC_METRICS), "events": [
                {**event, "bar": i, "timestamp": DATES[i]} for i, event in enumerate(rows)
            ]}
            for name, rows in events.items()
        },
    }
    row = {
        "window": [1, 2], "dataset_sha256": "b" * 64, "baseline": BASIC_METRICS,
        "challenger": BASIC_METRICS, "return_advantage": "0", "drawdown_reduction": "0",
        "passed": True, "reason": "return_advantage",
    }
    gate = {
        "schema_version": 2, "kind": "qbt.agent_lab.shadow_gate", "dataset_sha256": DIGEST,
        "spec": {
            "lab_spec": {**spec, "initial_cash": "100.00"},
            "thresholds": {
                "min_bars": 1, "min_return_advantage": "0.000049", "min_drawdown_reduction": "0.0000001",
                "max_return_shortfall": "0.00000001",
            },
        },
        "selected": "rule", "verdict": "reject",
        "train": {"window": [0, 1], "scores": {
            "dca": {**BASIC_METRICS, "twr": "0.00000031"},
            "rule": {**BASIC_METRICS, "twr": "0.00000032"},
            "agent": {**BASIC_METRICS, "twr": "0.00000033"},
        }},
        "automatic_promotion": False, "uncovered_ranges": [],
        "holdouts": [row, {**row, "window": [2, 3], "passed": False, "reason": "neither_threshold_met"}],
    }
    return comparison, gate


class StructureCheck(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.attributes = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)


class AgentLabReportTests(unittest.TestCase):
    def test_comparison_and_matching_gate_with_canonical_decimal_equivalence(self):
        comparison, gate = fixtures()
        out = render_report(comparison, gate)
        for text in (
            "Plain DCA", "Deferral rule", "Recorded agent", "2.50%", "20.00%", "Side-by-side decision timeline",
            'class="fill"><small>Fill', 'class="forced"><small>Deadline', 'class="defer"><small>Deferral',
            "Rejected on holdout", "[1, 2)", "[2, 3)", DIGEST, "TWR advantage",
            "Training scores [0, 1)", "0.000031%", "0.000032%", "0.000033%", "0.0049%", "0.00001%",
            "0.000001%", "independently funded account", "Bars not evaluated by the gate:</strong> None",
        ):
            self.assertIn(text, out)
        self.assertNotIn("Shadow gate", render_report(comparison))

    def test_dynamic_fields_are_escaped_and_document_has_no_external_resources(self):
        comparison, gate = fixtures()
        sample = '<img src="https://invalid.example/" onerror="bad()">'
        comparison["spec"]["symbol"] = sample
        gate["spec"]["lab_spec"]["symbol"] = sample
        comparison["participants"]["agent"]["events"][0]["event"] = sample
        comparison["participants"]["agent"]["events"][0]["<strong>"] = sample
        gate["holdouts"][1]["reason"] = sample
        out = render_report(comparison, gate)
        self.assertIn("&lt;img", out)
        self.assertIn("&lt;strong&gt;", out)
        self.assertNotIn(sample, out)
        parser = StructureCheck()
        parser.feed(out)
        self.assertTrue({"img", "script", "iframe", "a", "link"}.isdisjoint(parser.tags))
        self.assertTrue({"src", "href", "onerror"}.isdisjoint(dict(parser.attributes)))
        self.assertIn("Content-Security-Policy", out)

    def test_rejects_mismatched_hash_spec_window_or_verdict(self):
        for mutate, reason in [
            (lambda x: x.update(dataset_sha256="b" * 64), "dataset hash"),
            (lambda x: x["spec"]["lab_spec"].update(initial_cash="10"), "lab spec"),
            (lambda x: x["holdouts"][1].update(window=[1, 2]), "overlaps"),
            (lambda x: x.update(verdict="review"), "verdict disagrees"),
            (lambda x: x.update(automatic_promotion=True), "shadow-only"),
            (lambda x: x.update(uncovered_ranges=[[0, 1]]), "uncovered ranges"),
        ]:
            with self.subTest(reason=reason):
                comparison, gate = fixtures()
                mutate(gate)
                with self.assertRaisesRegex(ValueError, reason):
                    render_report(comparison, gate)

    def test_rejects_wrong_metric_event_or_coverage(self):
        comparison, _ = fixtures()
        for mutate, reason in [
            (lambda x: x["participants"]["dca"]["metrics"].update(twr="NaN"), "fixed-point"),
            (lambda x: x["participants"]["dca"]["metrics"].pop("twr"), "fixed-point"),
            (lambda x: x["participants"]["dca"]["events"][1].update(bar=True), "index"),
            (lambda x: x["participants"]["agent"]["events"][0].update(timestamp=DATES[1]), "disagree"),
            (lambda x: x["participants"]["rule"]["events"].pop(), "cover"),
        ]:
            with self.subTest(reason=reason):
                copy = deepcopy(comparison)
                mutate(copy)
                with self.assertRaisesRegex(ValueError, reason):
                    render_report(copy)

    def test_exact_display_preserves_small_signed_values(self):
        for value, expected in (("0.000049", "0.0049%"), ("0.0000001", "0.00001%"),
                                ("-0.000000000001", "-0.0000000001%"), ("0", "0.00%")):
            with self.subTest(value=value):
                self.assertEqual(_display_decimal(value, "TWR", percent=True), expected)

    def test_rejects_directional_controls_in_dynamic_fields(self):
        for code in (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)):
            with self.subTest(code=code):
                for decorate in (
                    lambda c, g, ch: c["spec"].update(symbol=f"TEST{ch}"),
                    lambda c, g, ch: c["participants"]["agent"]["events"][0].update(proposal=f"buy{ch}"),
                    lambda c, g, ch: g["holdouts"][1].update(reason=f"failed{ch}"),
                ):
                    comparison, gate = fixtures()
                    decorate(comparison, gate, chr(code))
                    with self.assertRaisesRegex(ValueError, "valid bounded text"):
                        render_report(comparison, gate)

    def test_cli_writes_new_html_and_rejects_overwrite_and_oversize(self):
        comparison, _ = fixtures()
        with tempfile.TemporaryDirectory() as td:
            source, out = Path(td) / "comparison.json", Path(td) / "report.html"
            source.write_text(json.dumps(comparison), encoding="utf-8")
            cmd = [sys.executable, "-m", "apps.agents.lab_report", "--comparison", str(source), "--output", str(out)]
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            self.assertEqual(out.read_text(encoding="utf-8"), render_report(comparison))
            bad = subprocess.run(cmd, check=False, capture_output=True, text=True)
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(out.read_text(encoding="utf-8"), render_report(comparison))
            with patch("apps.agents.lab_report.MAX_ARTIFACT_BYTES", 1), self.assertRaisesRegex(ValueError, "size"):
                _read(source)
