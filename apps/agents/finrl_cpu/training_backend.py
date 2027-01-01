"""CPU policy training and read-only validation for the registered Agent Lab clock."""

import random
from fractions import Fraction

import gymnasium as gym
import numpy as np
import torch
from apps.agents.lab_prereg import canonical, digest, file_digest
from stable_baselines3 import DQN
from stable_baselines3.common.callbacks import BaseCallback

from .dca_env import GAMMA

PARAMS = {
    "finrl-ppo": {"n_steps": 8, "batch_size": 8, "n_epochs": 2},
    "finrl-a2c": {"n_steps": 8},
    "sb3-dqn": {"batch_size": 8, "learning_starts": 8, "buffer_size": 10_000, "train_freq": 4},
}


class TrainingCycle(gym.Env):
    """SB3 auto-resets advance to the next independent daily-aligned episode."""

    def __init__(self, episodes):
        self.episodes = episodes
        self.index = -1
        self.action_space = episodes[0].action_space
        self.observation_space = episodes[0].observation_space

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self.index = (self.index + 1) % len(self.episodes)
        return self.episodes[self.index].reset(seed=seed, options=options)

    def step(self, action):
        return self.episodes[self.index].step(action)


def policy_hash(model):
    # Include registered buffers such as running moments, not just trainable weights.
    return digest(b"".join(v.detach().cpu().numpy().tobytes() for v in model.policy.state_dict().values()))


@torch.inference_mode()
def validate(model, env):
    before = policy_hash(model)
    obs, _ = env.reset()
    rows = []
    for bar in env._bars:
        action, _ = model.predict(obs, deterministic=True)
        obs, _, ended, _, info = env.step(action.item())
        rows.append({"timestamp": bar.time, "proposal": info["proposal"], "applied_bar": info["applied_bar"]})
        if not ended:
            quantity = next(e["quantity"] for e in info["events"]["agent"] if e["event"] == "observation")
    if not ended or policy_hash(model) != before:
        raise RuntimeError("incomplete validation or changed policy state")
    return rows, Fraction(quantity) / Fraction(info["metrics"]["agent"]["contributed"])


class ValidationCurve(BaseCallback):
    """Sample at the next rollout start, after the previous optimizer update."""

    def __init__(self, env, target, metadata, path, curve):
        super().__init__()
        self.validation = env
        self.target = target
        self.metadata = metadata
        self.path = path
        self.curve = curve
        self.reward = 0.0

    def _on_step(self):
        self.reward += float(self.locals["rewards"][0])
        return True

    def _on_rollout_start(self):
        if self.model.num_timesteps == self.target // 2:
            self.snapshot()

    def _on_training_end(self):
        self.snapshot()

    def snapshot(self):
        model = self.model
        step = model.num_timesteps
        if model._n_updates < 1:
            raise RuntimeError("checkpoint has no optimizer updates")
        target = self.path / str(step)
        target.mkdir()
        checkpoint = target / "policy.zip"
        # Loading an SB3 checkpoint reseeds the process. Keep validation out of training RNG streams.
        py, numpy, torch_rng = random.getstate(), np.random.get_state(), torch.get_rng_state()
        training = model.policy.training
        try:
            model.save(checkpoint)
            sha = file_digest(checkpoint)
            rows, score = validate(model, self.validation)
            restored = type(model).load(checkpoint, device="cpu")
            if policy_hash(restored) != policy_hash(model) or validate(restored, self.validation) != (rows, score):
                raise RuntimeError("reloaded policy disagrees with original")
        finally:
            random.setstate(py)
            np.random.set_state(numpy)
            torch.set_rng_state(torch_rng)
            model.policy.set_training_mode(training)
        export = target / "proposals.json"
        export.write_bytes(canonical(dict(self.metadata, checkpoint_sha256=sha, rows=rows)))
        self.curve.append({
            "step": step, "updates": model._n_updates, "training_reward": self.reward,
            "validation_btc_per_usd": str(score), "checkpoint_sha256": sha,
            "proposals_sha256": file_digest(export), "policy_sha256": policy_hash(model),
        })


def train(episodes, validation, steps, metadata, path, curve):
    from finrl.agents.stablebaselines3.models import DRLAgent

    name, seed = metadata["algorithm"], metadata["seed"]
    env = TrainingCycle(episodes)
    kwargs = dict(PARAMS[name], gamma=GAMMA, device="cpu")
    callback = ValidationCurve(validation, steps, metadata, path, curve)
    if name == "sb3-dqn":
        model = DQN("MlpPolicy", env, seed=seed, **kwargs)
        model.learn(total_timesteps=steps, callback=callback)
    else:
        agent = DRLAgent(env)
        model = agent.get_model(name.split("-")[1], model_kwargs=kwargs, seed=seed, verbose=0)
        agent.train_model(model, tb_log_name=name, total_timesteps=steps, callbacks=[callback])
    if model.num_timesteps != steps or [p["step"] for p in curve] != [steps // 2, steps]:
        raise RuntimeError("unexpected step count or incomplete checkpoint schedule")
