import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from apps.agents.lab_rx_grid import (
    Account,
    Bar,
    Feed,
    Grid,
    Order,
    Quote,
    Trade,
    observed_orders,
    read_policy,
    simulate,
)
from apps.agents.lab_rx_market import read_schedule
from apps.agents.lab_rx_protocol import Flow, Window, utc

D = Decimal
BASE = utc("2027-01-01T10:00:00Z")
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "agent-lab"


def at(offset):
    return BASE + timedelta(seconds=offset)


def quote(offset, bid, ask):
    return Quote(at(offset), at(offset), D(bid), D(ask))


def trade(offset, aggressor, price, quantity):
    return Trade(at(offset), aggressor, D(price), D(quantity))


def bar(start, end, opening, high, low, close, capacity):
    return Bar(at(start), at(end), *map(D, (opening, high, low, close, capacity)))


def fixture(name):
    return json.loads((EXAMPLES / ("rx-grid-" + name + "-synthetic.json")).read_text())


def window(cash="121.2", cutoff=8, extra=()):
    return Window(at(-10), at(cutoff), (Flow(at(-10), "EUR", D(cash), D(cash)), *extra))


def feed(*events, kind="trades"):
    return Feed(kind, "proxy", "synthetic", "synthetic", BASE, None, events)


def events(account, kind):
    return [event for event in account["ledger"] if event["type"] == kind]


class GridTests(unittest.TestCase):
    def setUp(self):
        self.policy = read_policy(fixture("policy"))
        self.schedule = read_schedule(fixture("schedule"))

    def test_partial_crossing_accounting_and_same_passive_eligibility(self):
        market = feed(
            quote(0, "9.9", "10.1"),
            quote(2, "9.9", "10.1"),
            quote(4, "9.9", "10.1"),
            trade(5, "sell", "8.5", "1"),
            trade(6, "sell", "8", "3"),
            trade(7, "buy", "11.5", "1"),
            quote(8, "10.9", "11.1"),
        )
        result = simulate(window(), market, self.policy, self.schedule)
        strict, inclusive = result["scenarios"]
        grid, passive = strict["grid"], strict["passive_sui"]
        self.assertEqual(strict["prelisting_net_funding_eur"], "121.2")
        self.assertEqual(passive, inclusive["passive_sui"])
        self.assertEqual(strict["eligible_quotes"], inclusive["eligible_quotes"])
        self.assertEqual(events(grid, "fill")[0]["at"], events(passive, "fill")[0]["at"])
        self.assertEqual(events(grid, "fill")[0]["price"], events(passive, "fill")[0]["price"])
        self.assertEqual(
            [(fill["price"], fill["quantity"], fill["remaining"]) for fill in events(grid, "fill")[1:]],
            [("9", "1", "1"), ("9", "1", "0"), ("11", "1", "1")],
        )
        self.assertEqual((grid["idle_cash_eur"], grid["sui_units"], grid["marked_eur"]), ("53.6", "7", "130.6"))
        self.assertEqual((grid["realized_inventory_pnl_eur"], grid["unrealized_inventory_pnl_eur"]), ("0.9", "8.5"))
        self.assertEqual(grid["realized_spread_eur"], "0")
        self.assertEqual((passive["marked_eur"], strict["grid_excess_eur"]), ("132", "-1.4"))
        self.assertEqual(inclusive["grid"]["marked_eur"], "136.6")
        self.assertEqual(result["scenario_wealth_range_eur"], ["130.6", "136.6"])
        self.assertEqual(result["settings_status"], "training_proxy")
        self.assertEqual(result["simulation_status"], "proxy")

    def test_retry_exhaustion_and_circuit_breaker(self):
        for breaker, reason in ((99, "retry_exhausted"), (1, "stop")):
            with self.subTest(breaker=breaker):
                policy = replace(self.policy, retry_budget=1, initial_fraction=D(0), circuit_breaker=breaker)
                account = Account(replace(self.schedule, maker=D(10)), D("0.0001"))
                grid = Grid(account, policy)
                grid.disabled.update(set(policy.levels) - {D(9)})
                grid.fund(at(0), D(19))
                for event in (
                    quote(0, "9.9", "10.1"),
                    quote(2, "8.6", "8.8"),
                    quote(3, "8.5", "8.7"),
                    quote(4, "8.5", "8.7"),
                    quote(6, "8.3", "8.5"),
                    quote(8, "9.9", "10.1"),
                ):
                    grid.on_quote(event)
                rejects = [row for row in account.ledger if row["type"] == "reject"]
                self.assertEqual(
                    [(row["price"], row["at"]) for row in rejects],
                    [(D(9), at(2)), (D("8.6"), at(6))] if breaker == 99 else [(D(9), at(2))],
                )
                self.assertIn(reason, [event["type"] for event in account.ledger])
                self.assertFalse(any(row["type"] == "fill" for row in account.ledger))
                self.assertEqual((account.cash, account.units, account.fee_eur), (D(19), D(0), D(0)))
                self.assertEqual(grid.free("buy"), D(19))

    def test_repriced_order_joins_back_of_same_price_queue_and_volume_is_shared(self):
        policy = replace(self.policy, tick=D("0.1"), initial_fraction=D(0))
        account = Account(self.schedule, D("0.0001"))
        grid = Grid(account, policy)
        grid.fund(at(0), D(100))
        grid.disabled.update(set(policy.levels) - {D(8), D(9), D(10)})
        grid.initialized = True
        grid.orders[D(9)] = Order(D(9), "buy", D("8.8"), D(2), 0, at(0), at(1), 1)
        grid.orders[D(8)] = Order(D(8), "buy", D(8), D(2), 0, at(0), at(1), 2)
        grid.sequence = 2
        grid.retries[D(10)] = (at(2), "buy", 1)
        grid.on_quote(quote(2, "8.7", "8.9"))
        grid.on_quote(quote(3, "8.7", "8.9"))
        grid.on_trade(trade(3, "sell", "7.5", "3"), through=True)
        grid.on_trade(trade(4, "sell", "7.5", "2"), through=True)
        fills = [row for row in account.ledger if row["type"] == "fill"]
        self.assertEqual([(row["slot"], row["quantity"]) for row in fills], [(D(9), D(2)), (D(8), D(1)), (D(10), D(2))])

    def test_bar_paths_stop_and_diverge_with_crossing_capacity(self):
        policy = replace(self.policy, bar_half_spread=D("0.1"))
        market = feed(
            bar(0, 2, "10", "10.2", "9.8", "10", "5"),
            bar(2, 4, "10", "10.2", "9.8", "10", "5"),
            bar(4, 6, "10", "10.2", "9.8", "10", "5"),
            bar(6, 8, "10", "12.5", "6.9", "10", "3"),
            kind="bars",
        )
        no_fill, low_first, high_first = simulate(window(), market, policy, self.schedule)["scenarios"]
        self.assertEqual([row["stop"] for row in (no_fill, low_first, high_first)], ["outside_grid"] * 3)
        self.assertEqual(events(no_fill["grid"], "stop")[0]["at"], "2027-01-01T10:00:08Z")
        self.assertEqual(len(events(no_fill["grid"], "fill")), 1)
        self.assertEqual([row["price"] for row in events(low_first["grid"], "fill")[1:]], ["9", "8"])
        self.assertEqual([row["price"] for row in events(high_first["grid"], "fill")[1:]], ["11", "12"])
        self.assertEqual(
            [row["grid"]["marked_eur"] for row in (no_fill, low_first, high_first)], ["120.6", "124.6", "124.6"]
        )

    def test_gap_outside_bounds_and_unfunded_withdrawal(self):
        market = feed(
            bar(0, 2, "10", "10.2", "9.8", "10", "5"),
            bar(2, 4, "10", "10.2", "9.8", "10", "5"),
            bar(6, 8, "14", "14", "10", "10", "5"),
            kind="bars",
        )
        report = simulate(window(), market, self.policy, self.schedule)["scenarios"][0]
        self.assertEqual(events(report["grid"], "stop")[0]["at"], "2027-01-01T10:00:06Z")
        self.assertEqual(len(events(report["grid"], "fill")), 1)
        withdrawal = Flow(at(7), "EUR", D("-70"), D("-70"))
        report = simulate(window(extra=(withdrawal,)), market, self.policy, self.schedule)["scenarios"][0]
        self.assertEqual(report["grid"]["status"], "unfunded_withdrawal")
        self.assertIsNone(report["grid_excess_eur"])

    def test_buy_shortfall_does_not_skip_inventory_eligible_sell(self):
        grid = Grid(Account(self.schedule, D("0.0001")), replace(self.policy, initial_fraction=D(1)))
        grid.fund(at(0), D("30.3"))
        grid.on_quote(quote(0, "9.9", "10.1"))
        grid.on_quote(quote(2, "9.9", "10.1"))
        grid.on_quote(quote(4, "9.9", "10.1"))
        grid.on_trade(trade(5, "buy", "14", "6"), through=True)
        self.assertEqual(grid.account.units, D(1))
        self.assertEqual(grid.account.cash, D(22))
        skips = [row["reason"] for row in grid.account.ledger if row["type"] == "skip"]
        self.assertIn("insufficient_inventory", skips)
        self.assertIn("insufficient_cash", skips)
        self.assertGreaterEqual(grid.free("buy"), D(0))
        self.assertGreaterEqual(grid.free("sell"), D(0))

    def test_base_currency_fees_preserve_inventory_and_pnl_bridge(self):
        schedule = replace(self.schedule, fee_currency="base", maker=D(100), taker=D(200))
        account = Account(schedule, D("0.0001"))
        account.fund(at(0), D(100))
        account.market_buy(quote(1, "9", "10"), D(100))
        self.assertEqual(account.units, D("9.8"))
        self.assertEqual(account.cost("sell", D(9), D(12)), D("9.09"))
        account.fill(at(2), "sell", D(9), D(12), D(12), "maker")
        report = account.result(D(11))
        self.assertEqual((report["idle_cash_eur"], report["sui_units"]), (D(108), D("0.71")))
        bridge = report["realized_inventory_pnl_eur"] + report["unrealized_inventory_pnl_eur"] - report["fee_cost_eur"]
        self.assertEqual((bridge, report["net_pnl_eur"]), (D("15.81"), D("15.81")))
        self.assertEqual(report["fees"], {"SUI": D("0.29")})

    def test_observed_diagnostics_and_fee_completeness(self):
        document = fixture("orders")
        report = observed_orders(document)
        self.assertEqual(report, observed_orders({**document, "orders": list(reversed(document["orders"]))}))
        self.assertEqual(report["attribution"], "unassigned")
        self.assertEqual(report["summary"]["known_fees"], {"EUR": "0.01"})
        self.assertEqual(report["summary"]["fee_unknown_fills"], 1)
        self.assertEqual(report["summary"]["partial_orders"], 1)
        self.assertEqual(report["bursts"][0]["repeated_rejections"], 1)
        self.assertEqual(report["bursts"][0]["accepted_orders"], 1)

    def test_cli_reproduces_fixture_and_refuses_overwrite(self):
        command = [
            sys.executable,
            "-m",
            "apps.agents.lab_rx_grid",
            "simulate",
            *(
                arg
                for item in ("policy", "schedule", "feed", "funding")
                for arg in ("--" + item, str(EXAMPLES / ("rx-grid-" + item + "-synthetic.json")))
            ),
        ]
        with tempfile.TemporaryDirectory() as target:
            first, second = Path(target) / "first.json", Path(target) / "second.json"
            for out in (first, second):
                subprocess.run([*command, "--out", str(out)], check=True)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(first.read_bytes())["scenario_wealth_range_eur"], ["130.6", "136.6"])
            replay = subprocess.run([*command, "--out", str(first)], capture_output=True, check=False)
            self.assertEqual(
                (replay.returncode, replay.stderr), (2, b"invalid grid inputs or unavailable output path\n")
            )
