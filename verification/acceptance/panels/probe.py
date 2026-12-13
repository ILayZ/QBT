"""Read only input values. Expected answers stay in the supervisor process."""

import json
import sys
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, ".")


def schedule(args):
    from apps.agents.lab import contribution_schedule

    size, start, interval, horizon = args
    spec = dict(every_bars=interval, max_deferral_bars=horizon)
    return [[c.start, c.due_at_close] for c in contribution_schedule(size, spec, start)]


def holdout(args):
    from apps.agents.lab_gate import classify_holdout

    gain, reduction, advantage, improvement, shortfall = [Decimal(x) / 10000 for x in args]
    return classify_holdout(
        gain, reduction, SimpleNamespace(advantage=advantage, improvement=improvement, shortfall=shortfall)
    )


def budget(args):
    from apps.agents.model_gateway import ModelConfig

    return ModelConfig("openai", "fixture-2030-01-01", *args, 1, 10**15).reservation


def seed(x):
    from apps.agents.lab_bootstrap import config
    from apps.agents.paper import InvalidInput

    try:
        config(x)
        return True
    except InvalidInput:
        return False


if __name__ == "__main__":
    fn = dict(schedule=schedule, holdout=holdout, budget=budget, seed=seed)[sys.argv[1]]
    print(json.dumps([fn(x) for x in json.load(sys.stdin)]))
