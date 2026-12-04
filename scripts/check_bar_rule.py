"""Exercise user rule definitions through CLI run, replay and walk-forward."""
import csv
import json
import subprocess
import sys
import tempfile
from pathlib import Path

binary = Path(sys.argv[1]).resolve()
fixture = Path("data/bar-rule-hourly.csv").resolve()
example = json.loads(Path("examples/close-above-open.json").read_text())
document = Path("examples/rules/close-above-open.json").read_text()
long_dataset = Path("data/sample_btc_1h.csv").resolve()

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    rule = root / "rule.json"

    def run(*args, check=True):
        return subprocess.run([binary, *args], cwd=root, check=check, capture_output=True, text=True)

    for revision, amount in [(1, 100), (2, 200)]:
        definition = {**example, "revision": revision, "amount": amount}
        rule.write_text(json.dumps(definition))
        run("run", "--strategy", "@rule.json", "--input", fixture, "--fee", "0", "--slippage", "0",
            "--ledger", f"{revision}.csv", "--save-manifest", f"{revision}.json")
        manifest = json.loads((root / f"{revision}.json").read_text())
        assert manifest["spec"]["strategies"] == [{"BarRuleV1": definition}]
        with (root / f"{revision}.csv").open() as f:
            event, = csv.DictReader(f)
        assert event["strategy"] == definition["name"]
        assert "00:00:00" in event["signal_time"] and "01:00:00" in event["execution_time"]
        assert float(event["price"]) == 20 and float(event["quantity"]) == amount / 20

    run("walk-forward", "--strategy", "@rule.json", "--input", long_dataset,
        "--train", "1", "--test", "1", "--step", "1", "--summary", "windows.json")
    summary = json.loads((root / "windows.json").read_text())
    assert summary["spec"]["strategies"] == [{"BarRuleV1": definition}]
    assert len(summary["windows"]) > 1
    assert all(w["initial_capital"] == 10000 for w in summary["windows"])
    rule.write_text(json.dumps({**definition, "buy_when": "close_below_open", "amount": 150}))
    run("run", "--strategy", "@rule.json", "--input", fixture, "--fee", "0", "--slippage", "0",
        "--ledger", "bearish.csv")
    with (root / "bearish.csv").open() as f:
        bearish, = csv.DictReader(f)
    assert "01:00:00" in bearish["signal_time"] and "02:00:00" in bearish["execution_time"]
    assert float(bearish["price"]) == 15 and float(bearish["quantity"]) == 10
    rule.unlink()
    run("replay", "--manifest", "1.json", "--input", fixture, "--ledger", "repeat.csv")
    assert (root / "repeat.csv").read_bytes() == (root / "1.csv").read_bytes()
    rule.write_text(document)
    run("run", "--strategy", "@rule.json", "--input", fixture, "--fee", "0", "--slippage", "0",
        "--ledger", "document.csv", "--save-manifest", "document.json")
    assert (root / "document.csv").read_bytes() == (root / "1.csv").read_bytes()
    rule.unlink()
    run("replay", "--manifest", "document.json", "--input", fixture, "--ledger", "document-repeat.csv")
    assert (root / "document-repeat.csv").read_bytes() == (root / "document.csv").read_bytes()

    for invalid in [{"buy_when": "unknown"}, {"amount": 0}, {"revision": 0}, {"name": "DCA"},
                    {"name": "bad,name"}, {"unrecognized": True}]:
        rule.write_text(json.dumps({**example, **invalid}))
        result = run("run", "--strategy", "@rule.json", "--input", fixture,
                     "--manifest-only", "--save-manifest", "invalid.json", check=False)
        assert result.returncode and not (root / "invalid.json").exists(), invalid
