"""Opt-in CPU environment checks. Run explicitly with unittest in the ML venv."""

import json
import math
import random
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, getcontext
from pathlib import Path

import gymnasium as gym
import numpy as np
from apps.agents.finrl_cpu.dca_env import ACTIONS, FEATURES, REWARD_SCALE, QbtDcaEnv
from apps.agents.lab import compare
from apps.agents.paper import read_bars
from gymnasium.utils.env_checker import check_env

FIXTURE = Path(__file__).resolve().parents[1] / "examples/agent-lab"
SPEC = json.loads((FIXTURE / "rl-protocol.json").read_text())["lab"]


def fixture(size):
    start = read_bars(FIXTURE / "rl-bars.csv")[0][0]
    bars = [
        replace(start, timestamp=start.timestamp + timedelta(hours=i), open=Decimal(9000 + (i * 197) % 2111))
        for i in range(size)
    ]
    return bars, np.arange(size * 4).reshape(size, 4) / 100


class EnvironmentTests(unittest.TestCase):
    def test_checkers_and_invalid_actions(self):
        env = QbtDcaEnv(*fixture(12), SPEC)
        with self.assertRaises(gym.error.ResetNeeded):
            env.step(1)
        check_env(env, skip_render_check=True)
        env.reset()
        for bad in (-1, 2, True, np.bool_(False), 1.0, "buy", None, np.array([1])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                env.step(bad)
        self.assertEqual(env.step(np.int64(1))[4]["applied_bar"], 1)

    def test_comparator_parity(self):
        rng = random.Random(447)
        for size, changes in (
            (27, {}), (28, {}), (55, {"every_bars": 1, "max_deferral_bars": 5}),
            (17, {"max_deferral_bars": 0, "every_bars": 2}), (12, {"contribution": "0.00000001"}),
        ):
            bars, features = fixture(size)
            spec = {**SPEC, **changes}
            env = QbtDcaEnv(bars, features, spec)
            for actions in ([1] * size, [0] * size, rng.choices(range(2), k=size)):
                with self.subTest(size=size, changes=changes, actions=actions):
                    shifted = ["defer"] + [ACTIONS[a] for a in actions[:-1]]
                    expected = compare(bars, "a" * 64, {**spec, "agent_actions": shifted})["participants"]
                    _, initial = env.reset()
                    history = initial["events"]
                    rewards = []
                    for i, action in enumerate(actions):
                        _, reward, end, truncated, info = env.step(action)
                        rewards.append(reward / REWARD_SCALE)
                        self.assertEqual(info["proposal"], ACTIONS[action])
                        self.assertFalse(truncated)
                        self.assertEqual(end, i == size - 1)
                        if not end:
                            self.assertEqual(info["applied_bar"], i + 1)
                            for policy in history:
                                history[policy].extend(info["events"][policy])
                    self.assertIsNone(info["applied_bar"])
                    self.assertEqual(rewards[-1], 0)
                    quantities = {}
                    for policy, events in history.items():
                        self.assertEqual(events, expected[policy]["events"])
                        self.assertEqual(info["metrics"][policy], expected[policy]["metrics"])
                        quantities[policy] = Decimal(next(e["quantity"] for e in reversed(events)
                                                          if e["event"] == "observation"))
                    delta = float(quantities["agent"] - quantities["dca"])
                    self.assertAlmostEqual(math.fsum(rewards), delta, delta=1e-12)
                    with self.assertRaises(gym.error.ResetNeeded):
                        env.step(0)

    def test_clock_rewards_and_reset(self):
        bars, features = fixture(4)
        env = QbtDcaEnv(bars, features, {**SPEC, "fee_fraction": "0", "slippage_fraction": "0"})
        original_precision = getcontext().prec
        first, info = env.reset()
        self.assertEqual(info["events"]["agent"][-1]["proposal"], "defer")
        self.assertEqual(first[-2:].tolist(), [1, 2])
        _, debit, _, _, info = env.step(1)
        self.assertEqual(info["events"]["agent"][-1]["execute_bar"], 2)
        self.assertEqual(debit, -(100 * REWARD_SCALE // 9197))
        self.assertEqual(env.step(0)[1], 100 * REWARD_SCALE // 9394)
        self.assertEqual(getcontext().prec, original_precision)
        np.testing.assert_array_equal(env.reset()[0], first)
        env.step(0)
        self.assertEqual(env.step(0)[4]["events"]["agent"][-1]["reason"], "deadline")
        self.assertEqual(env.step(0)[1], 100 * REWARD_SCALE // 9591)

    def test_causal_prefix(self):
        bars, features = fixture(12)
        env = QbtDcaEnv(bars, features, SPEC)
        bars[2] = replace(bars[2], open=Decimal("3"), close=Decimal("4"))
        features[2:] *= 100
        other = QbtDcaEnv(bars, features, SPEC)
        np.testing.assert_array_equal(env.reset()[0], other.reset()[0])
        left, right = env.step(1), other.step(1)
        np.testing.assert_array_equal(left[0], right[0])
        self.assertEqual(left[1:], right[1:])
        self.assertNotEqual(env.step(0)[1], other.step(0)[1])

    def test_multi_year_training_keeps_complete_tranches_and_all_rows(self):
        bars, _ = fixture(19_970)
        with tempfile.TemporaryDirectory() as tmp:
            prices, features = Path(tmp) / "bars.csv", Path(tmp) / "features.csv"
            prices.write_text("timestamp,open,close\n" + "".join(f"{b.time},10000,10000\n" for b in bars))
            features.write_text("timestamp," + ",".join(FEATURES) + "\n" + "".join(f"{b.time},0,0,0,0\n" for b in bars))
            with self.assertRaisesRegex(ValueError, "capacity"):
                QbtDcaEnv.from_csv(prices, features, SPEC)
            chunks = list(QbtDcaEnv.training_episodes(prices, features, SPEC))
            self.assertEqual([len(c._bars) for c in chunks], [9984, 9986])
            self.assertEqual([b.time for c in chunks for b in c._bars], [b.time for b in bars])
            self.assertEqual(sum(len(c._schedule) for c in chunks), len(range(0, len(bars) - 3, 24)))
            for env in chunks:
                self.assertEqual(env.reset()[1]["events"]["agent"][-1]["proposal"], "defer")

    def test_csv_alignment_and_validation(self):
        source = FIXTURE / "rl-bars.csv"
        bars, _ = read_bars(source)
        header = "timestamp," + ",".join(FEATURES) + "\n"
        rows = [f"{b.time},1,2,3,4\n" for b in bars]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "features.csv"
            path.write_text(header + "".join(rows))
            env = QbtDcaEnv.from_csv(source, path, SPEC)
            self.assertEqual(env.reset()[0][:4].tolist(), [1, 2, 3, 4])
            for bad in (rows[:-1], list(reversed(rows)), [rows[0].replace(",4", ",nan"), *rows[1:]]):
                path.write_text(header + "".join(bad))
                with self.assertRaises(ValueError):
                    QbtDcaEnv.from_csv(source, path, SPEC)
        with self.assertRaises(ValueError):
            QbtDcaEnv(bars[:2] + bars[3:], np.zeros((11, 4)), SPEC)
        with self.assertRaises(ValueError):
            QbtDcaEnv(*fixture(12), {**SPEC, "agent_actions": ["buy"] * 12})
