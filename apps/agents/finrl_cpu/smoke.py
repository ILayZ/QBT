"""Offline CPU exercise for a pinned, minimal FinRL DRLAgent source tree."""

import hashlib
import json
import resource
import sys
import tarfile
import tempfile
import time
from pathlib import Path

REVISION = "be9fca7f592fabada1efce64ffeb013b07a5c453"
SOURCES = {
    "LICENSE": "486a06be9075686b75b35649de0adf9076508c5d0cc5b00af7928b7a96bffe65",
    "finrl/config.py": "48675567fd7b797d228b2d5729e7b00f824894a2303c8bb51ec62b9389c9b70e",
    "finrl/agents/stablebaselines3/models.py": "fb55a1dd07adbd0a292c8355cb706a37e40dbcb78a561bf86dfc4d4d1becc84f",
    "finrl/meta/preprocessor/preprocessors.py": "fac7a79581887745acef86ffa0333f17b2fb6bd38eb94f7f9ea320c437020735",
    "finrl/meta/preprocessor/yahoodownloader.py": "d0931b782fa2bdfef35fc988abf07aa71b951b47af63cb46ac38f699c019d9cd",
    "finrl/meta/env_stock_trading/env_stocktrading.py":
        "5189db4c382e3787b38b3092acd3fea6c9e5ca2377deedc0293e1043164e1cb0",
}


def stage(archive, root):
    """Use only hash-verified files, excluding the eager broker imports in finrl/__init__.py."""
    with tarfile.open(archive, "r:gz") as source:
        for name, digest in SOURCES.items():
            member = source.getmember(f"FinRL-{REVISION}/{name}")
            if not member.isfile() or member.size > 1_000_000:
                raise ValueError(f"Unexpected FinRL entry: {name}")
            data = source.extractfile(member).read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"FinRL source mismatch: {name}")
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    (root / "finrl/__init__.py").touch()


def exercise(name, root):
    import gymnasium as gym
    from finrl.agents.stablebaselines3.models import DRLAgent
    from stable_baselines3 import DQN

    env = gym.make("CartPole-v1", max_episode_steps=8)
    try:
        if name == "dqn":
            backend = "stable_baselines3.DQN"
            model = DQN("MlpPolicy", env, buffer_size=64, learning_starts=4, batch_size=4, device="cpu", seed=445)
            model.learn(total_timesteps=32)
        else:
            backend = "finrl.DRLAgent"
            kwargs = {"device": "cpu", "n_steps": 8}
            if name == "ppo":
                kwargs.update(batch_size=8, n_epochs=2)
            agent = DRLAgent(env)
            model = agent.get_model(name, model_kwargs=kwargs, verbose=0, seed=445)
            agent.train_model(model, tb_log_name=name, total_timesteps=32)

        if model.num_timesteps != 32 or model._n_updates < 1 or model.device.type != "cpu":
            raise RuntimeError(f"Incomplete CPU training: {name}")
        checkpoint = root / f"{name}.zip"
        model.save(checkpoint)
        restored = type(model).load(checkpoint, device="cpu")
        actions = []
        obs, _ = env.reset(seed=445)
        for _ in range(8):
            action, _ = restored.predict(obs, deterministic=True)
            expected, _ = model.predict(obs, deterministic=True)
            if not env.action_space.contains(action) or action.item() != expected.item():
                raise RuntimeError(f"Invalid or changed prediction: {name}")
            actions.append(action.item())
            obs, _, terminated, truncated, _ = env.step(action.item())
            if terminated or truncated:
                break
        return dict(
            algorithm=name, backend=backend, steps=model.num_timesteps, updates=model._n_updates, actions=actions
        )
    finally:
        env.close()


def main(archive):
    start = time.perf_counter()
    attempts = []

    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            attempts.append(event)
            raise RuntimeError(f"Network use in offline smoke: {event}")

    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stage(archive, root)
        sys.path.insert(0, tmp)
        import torch

        if torch.version.cuda is not None:
            raise RuntimeError("Expected CPU-only PyTorch")
        torch.set_num_threads(1)
        results = [exercise(name, root) for name in ("ppo", "a2c", "dqn")]
        if attempts:
            raise RuntimeError(f"Unexpected network attempts: {attempts}")
        report = {
            "finrl": REVISION,
            "torch": torch.__version__,
            "results": results,
            "wall_seconds": round(time.perf_counter() - start, 3),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        }
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1])
