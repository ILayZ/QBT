"""One causal Agent Lab slice per Gymnasium episode. Optional ML dependencies."""

import csv
from datetime import timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path

import gymnasium as gym
import numpy as np
from apps.agents import lab
from apps.agents.lab_prereg import timestamp
from apps.agents.paper import MAX_BARS, Bar, InvalidInput, parse_decimal

FEATURES = ("return_1h", "return_24h", "volatility_24h", "candle_return")
ACTIONS = ("defer", "buy")
REWARD_SCALE = 100_000_000  # satoshis per BTC, fixed before training
GAMMA = 1.0


def _filled(events: list[dict]) -> Decimal:
    return sum((Decimal(e["quantity"]) for e in events if e["event"] == "fill"), Decimal(0))


def _aligned_rows(bars_path: Path, features_path: Path):
    with (
        bars_path.open(encoding="utf-8", newline="") as prices,
        features_path.open(encoding="utf-8", newline="") as features,
    ):
        bars = csv.reader(prices, strict=True)
        rows = csv.reader(features, strict=True)
        if next(bars, []) != ["timestamp", "open", "close"] or next(rows, []) != ["timestamp", *FEATURES]:
            raise InvalidInput("unexpected RL slice columns")
        previous = None
        for bar, row in zip(bars, rows, strict=True):
            if len(bar) != 3 or len(row) != 5 or row[0] != bar[0]:
                raise InvalidInput("feature timestamp or width mismatch")
            current = timestamp(bar[0])
            if previous is not None and current - previous != timedelta(hours=1):
                raise InvalidInput("expected consecutive hourly bars")
            previous = current
            yield Bar(current, parse_decimal(bar[1], "open", positive=True),
                      parse_decimal(bar[2], "close", positive=True)), [float(x) for x in row[1:]]


class QbtDcaEnv(gym.Env):
    """Emit a raw proposal at each close, including the unused final slot."""

    @classmethod
    def from_csv(cls, bars_path: Path, features_path: Path, spec: dict, *, valuation_only=frozenset()):
        bars, features = [], []
        for bar, row in _aligned_rows(bars_path, features_path):
            if len(bars) >= MAX_BARS:
                raise InvalidInput("slice exceeds comparator capacity")
            bars.append(bar)
            features.append(row)
        return cls(bars, features, spec, valuation_only=valuation_only)

    @classmethod
    def training_episodes(cls, bars_path: Path, features_path: Path, spec: dict, *, valuation_only=frozenset()):
        """Stream long training histories without splitting any daily tranche."""
        if (spec.get("every_bars"), spec.get("max_deferral_bars")) != (24, 2):
            raise InvalidInput("training chunks require the v1 daily schedule")
        chunk = (MAX_BARS // 24) * 24
        bars, features = [], []
        for bar, row in _aligned_rows(bars_path, features_path):
            bars.append(bar)
            features.append(row)
            if len(bars) > MAX_BARS:
                yield cls(bars[:chunk], features[:chunk], spec, valuation_only=valuation_only)
                bars, features = bars[chunk:], features[chunk:]
        yield cls(bars, features, spec, valuation_only=valuation_only)

    def __init__(self, bars: list[Bar], features, spec: dict, *, valuation_only=frozenset()):
        super().__init__()
        lab.validate_bar_values(bars)
        if any(b.timestamp.minute or b.timestamp.second or b.timestamp.microsecond for b in bars) or any(
            b.timestamp - a.timestamp != timedelta(hours=1) for a, b in zip(bars[:-1], bars[1:], strict=True)
        ):
            raise InvalidInput("expected consecutive hourly bars")
        if not isinstance(spec, dict) or "agent_actions" in spec or spec.get("symbol") != "BTC/USD":
            raise InvalidInput("expected BTC/USD pre-decision lab settings")
        self._bars = list(bars)
        self._settings = lab.validate_spec({**spec, "agent_actions": ["defer"] * len(bars)}, len(bars))
        self._schedule = lab.checked_schedule(len(bars), self._settings, 0)
        lab.check_valuation_windows(self._bars, self._schedule, valuation_only)
        self._valuation_only = valuation_only
        self._features = np.array(features, dtype=np.float32, copy=True)
        if self._features.shape != (len(bars), len(FEATURES)) or not np.isfinite(self._features).all():
            raise InvalidInput("expected four finite features per bar")
        self.action_space = gym.spaces.Discrete(2)
        self.observation_space = gym.spaces.Box(
            -np.finfo(np.float32).max, np.finfo(np.float32).max, shape=(len(FEATURES) + 3,), dtype=np.float32,
        )
        self._index = len(bars)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self._index = 0
        self._actions = ["defer"] * len(self._bars)
        spec = {**self._settings, "agent_actions": self._actions}
        self._frames = {
            policy: lab.policy_frames(self._bars, spec, self._schedule, policy, audit_idle=True,
                                      valuation_only=self._valuation_only)
            for policy in ("agent", "dca")
        }
        obs, _, info = self._advance()
        return obs, info

    def _advance(self):
        events = {name: next(frames) for name, frames in self._frames.items()}
        with localcontext(Context(prec=64)):
            reward = float((_filled(events["agent"]) - _filled(events["dca"])) * REWARD_SCALE)
        pending = [e for e in events["agent"] if e["event"] == "decision" and e["outcome"] == "defer"]
        cadence = self._settings["every_bars"]
        phase = (self._index % cadence) / cadence
        remaining = min((e["due_bar"] - 1 - self._index for e in pending), default=0)
        obs = np.array([*self._features[self._index], phase, len(pending), remaining], dtype=np.float32)
        return obs, reward, {"bar": self._index, "events": events}

    def step(self, action):
        if self._index >= len(self._bars):
            raise gym.error.ResetNeeded("reset before starting a slice")
        if isinstance(action, (bool, np.bool_)) or not self.action_space.contains(action):
            raise InvalidInput("expected action 0 (defer) or 1 (buy)")
        raw = ACTIONS[int(action)]
        self._index += 1
        if self._index == len(self._bars):
            # Flush metrics and check that all admitted tranches have settled.
            metrics = {}
            for name, frames in self._frames.items():
                try:
                    next(frames)
                except StopIteration as done:
                    metrics[name] = done.value
                else:
                    raise RuntimeError("unexpected extra comparator frame")
            info = {"proposal": raw, "applied_bar": None, "metrics": metrics}
            return np.zeros(self.observation_space.shape, np.float32), 0.0, True, False, info

        self._actions[self._index] = raw
        obs, reward, info = self._advance()
        info.update(proposal=raw, applied_bar=self._index)
        return obs, reward, False, False, info
