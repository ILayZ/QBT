"""Only run inside a pinned historical snapshot. No import from the live checkout."""

import copy
import importlib
import json
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path


def timestamps(t):
    bars = t.BARS.copy()
    bars[4] = t.Bar(bars[3].timestamp, bars[4].open, bars[4].close)
    try:
        t.evaluate(bars, "a" * 64, t.SPEC)
    except t.InvalidInput:
        return "rejected"
    return "accepted"


def calendar(t):
    from apps.agents.lab import compare

    spec = copy.deepcopy(t.SPEC)
    bars = [t.Bar(t.START + t.timedelta(hours=i), t.Decimal(100), t.Decimal(100)) for i in range(25)]
    spec["lab_spec"].update(every_bars=3, agent_actions=["defer"] * 25)
    spec.update(train=[0, 7], holdouts=[[7, 15], [16, 25]])
    schedule = []

    def observe(bars, sha, inputs, **kwargs):
        start = (bars[0].timestamp - t.START) // t.timedelta(hours=1)
        result = compare(bars, sha, inputs, **kwargs)
        schedule.extend(start + entry["bar"] for entry in result["schedule"])
        return result

    t.evaluate(bars, "a" * 64, spec, comparator=observe)
    return schedule


def budget(t):
    fixture = t.CollectorTests()
    fixture.setUp()
    try:
        try:
            fixture.initialize(replace(t.CONFIG, max_calls=t.N - 1))
        except t.InvalidInput:
            return "rejected"
        return "accepted"
    finally:
        fixture.doCleanups()


def twr(t):
    from apps.agents.lab_bootstrap import sample
    from apps.agents.paper import InvalidInput

    events = [dict(event="observation", bar=i, twr_index="1") for i in range(64)]
    participants = {"dca": {"events": events}, "agent": {"events": events[:-1]}}
    try:
        result = sample(participants, "agent", 64, 42, "a" * 64, regular=True)
    except InvalidInput:
        return "rejected"
    return result["status"]


def race(t):
    fixture = t.FeedRunnerTests()
    fixture.setUp()
    try:
        fixture.initialize()
        fixture.at_close(0)

        def slow(epoch, timeout):
            if fixture.tick(model_transport=fixture.fake_model)["outcome"] != "captured":
                raise RuntimeError("concurrent writer did not capture")
            fixture.at_close(1)
            return t.feed._fixture_get(epoch, timeout)

        result = fixture.tick(feed_transport=slow, model_transport=fixture.fake_model)
        return [result["outcome"], len(fixture.model_calls)]
    finally:
        fixture.doCleanups()


def main(module, mode):
    sys.path.insert(0, str(Path.cwd()))
    tests = importlib.import_module("apps.agents.tests.test_lab_" + module)
    start = time.perf_counter_ns()
    if mode == "baseline":
        suite = unittest.defaultTestLoader.loadTestsFromModule(tests)
        run = unittest.TextTestRunner().run(suite)
        if not run.testsRun or not run.wasSuccessful() or run.skipped or run.expectedFailures:
            raise SystemExit("baseline incomplete")
        value = run.testsRun
    else:
        value = dict(timestamps=timestamps, calendar=calendar, budget=budget, twr=twr, race=race)[mode](tests)
    print(json.dumps(dict(value=value, python=sys.version.split()[0], elapsed_ns=time.perf_counter_ns() - start)))


if __name__ == "__main__":
    main(*sys.argv[1:])
