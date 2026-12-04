"""Check that the CLI's EUR report stays useful outside the running workspace."""

import csv
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from shared import BINARY

pytestmark = pytest.mark.browser

NO_CLOSED_TRADES = "N/A (no closed trades)"


@pytest.fixture(scope="module")
def offline_report_browser():
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chrome)
        try:
            yield browser
        finally:
            browser.close()


def write_prices(path, bars):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
        for index, (opening, close) in enumerate(bars):
            utc = (start + timedelta(hours=index)).isoformat()
            writer.writerow((utc, opening, max(opening, close) + 1, min(opening, close) - 1, close, 100))


def cli(directory, *args):
    outcome = subprocess.run(
        [str(Path(BINARY).resolve()), *args], cwd=directory, capture_output=True, text=True, timeout=30,
    )
    assert outcome.returncode == 0, (args, outcome.stdout, outcome.stderr)


@pytest.mark.parametrize("exit_price", [None, 130, 90], ids=["cash-and-buy-only", "only-winner", "only-loss"])
def test_exported_report_renders_offline(tmp_path, offline_report_browser, exit_price):
    source = tmp_path / "source.csv"
    if exit_price is None:
        write_prices(source, [(100, 101), (110, 111), (116, 120), (121, 130)])
        strategy = "all"
        # DCA signals at the first close and spends EUR 100 at the next open (110).
        expected = {
            "Cash": (1000.0, [], None, None, NO_CLOSED_TRADES, NO_CLOSED_TRADES),
            "DCA": (900 + 100 / 110 * 130, [("buy", 110)], None, None, NO_CLOSED_TRADES, NO_CLOSED_TRADES),
        }
    else:
        write_prices(source, [(100, 100)] * 20 + [(100, 120), (110, 90), (exit_price, 85)] + [(85, 85)] * 4)
        strategy = "MomentumSMA"
        # The close at 120 triggers entry; the next close at 90 triggers exit.
        win = exit_price > 110
        expected = {
            strategy: (
                900 + 100 / 110 * exit_price,
                [("buy", 110), ("sell", exit_price)],
                1.0 if win else 0.0,
                "infinite" if win else 0.0,
                "100.0%" if win else "0.0%",
                "∞ (no realized losses)" if win else "0.00",
            ),
        }

    cli(
        tmp_path, "run", "--input", "source.csv", "--strategy", strategy, "--capital", "1000",
        "--order-amount", "100", "--fee", "0", "--slippage", "0", "--quote-currency", "EUR",
        "--summary", "summary.json", "--ledger", "orders.csv", "--equity", "equity.json",
        "--report-data", "saved.json", "--output", "original.html",
    )
    source.unlink()
    cli(tmp_path, "report", "--input", "saved.json", "--output", "restored.html")
    restored = tmp_path / "restored.html"
    assert restored.read_bytes() == (tmp_path / "original.html").read_bytes()

    summary = json.loads((tmp_path / "summary.json").read_text())
    equity = json.loads((tmp_path / "equity.json").read_text())
    assert summary["quote_currency"] == "EUR"
    by_name = {row["name"]: row for row in summary["portfolios"]}
    curves = {row["name"]: row["values"] for row in equity["portfolios"]}
    with (tmp_path / "orders.csv").open(newline="") as stream:
        ledger = list(csv.DictReader(stream))

    calls = []

    def record_network_request(request):
        if request.url.startswith(("http://", "https://")):
            calls.append(request.url)

    context = offline_report_browser.new_context(offline=True, viewport={"width": 390, "height": 844})
    try:
        context.on("request", record_network_request)
        page = context.new_page()
        page.goto(restored.as_uri())
        chart_title = "Strategy comparison" if strategy == "all" else "Equity curve"
        chart = page.locator("section").filter(has=page.get_by_role("heading", name=chart_title, exact=True))
        expect(chart.locator("svg")).to_be_visible()
        expect(chart.get_by_text("Equity (EUR)", exact=True)).to_be_visible()
        # Plotters uses two-point polylines for axes, ticks and legend swatches.
        # The series have one vertex per bar, including the horizontal Cash curve.
        series = chart.locator("svg polyline").evaluate_all(
            """lines => lines.map(line => ({
                points: line.points.numberOfItems,
                width: line.getBBox().width,
                height: line.getBBox().height,
            })).filter(line => line.points > 2)""",
        )
        assert sorted(line["points"] for line in series) == sorted(map(len, curves.values())), series
        assert all(line["width"] > 0 for line in series), series
        assert any(line["height"] > 0 for line in series), series
        for name, (final, expected_fills, win_rate, factor, html_win, html_factor) in expected.items():
            row = by_name[name]
            fills = [order for order in ledger if order["strategy"] == name and order["status"] == "filled"]
            assert [(order["side"], float(order["price"])) for order in fills] == expected_fills
            assert [float(order["quantity"]) for order in fills] == pytest.approx([100 / 110] * len(fills))
            assert row["final_equity"] == pytest.approx(final)
            assert curves[name][-1] == pytest.approx(final)
            assert row["completed_trades"] == (1 if exit_price is not None else 0)
            assert (row["win_rate"], row["profit_factor"]) == (win_rate, factor)

            report = page.locator(".report-section").filter(has=page.get_by_role("heading", name=name, exact=True))
            for label, value in {
                "Final Value": f"{final:.2f} EUR",
                "Win Rate": html_win,
                "Profit Factor": html_factor,
            }.items():
                metric = report.get_by_role("row").filter(has=page.get_by_role("cell", name=label, exact=True))
                expect(metric.get_by_role("cell", name=value, exact=True)).to_be_visible()
        assert calls == []
    finally:
        context.close()
