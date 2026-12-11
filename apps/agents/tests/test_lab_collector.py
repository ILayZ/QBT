"""Model capture integrates with the recorder without using provider credentials or a network."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from dataclasses import asdict, replace
from pathlib import Path

from apps.agents import lab_collector as collector
from apps.agents import lab_forward as forward
from apps.agents.lab import compare
from apps.agents.lab_gate import evaluate
from apps.agents.model_gateway import HttpResponse, ModelConfig
from apps.agents.paper import InvalidInput, hash_bytes, json_bytes, read_bars
from apps.agents.tests.test_lab_forward import START, STEP, N, plan, proposal, receipt, stamp

PROMPT = b'Return buy or defer using only the supplied closed bar.'
KEY = "not-a-real-credential"
CONFIG = ModelConfig("openai", "fixture-2030-01-01", 4096, 32, 50, 100, N, 10_000_000)


def packet(slot):
    return {"feed_id": plan()["feed_id"], "symbol": "TEST",
            "bar_open": stamp(START + STEP * slot), "bar_close": stamp(START + STEP * (slot + 1)),
            "open": str(99 + slot), "close": str(100 + slot)}


def response(model=CONFIG.model, action="defer", **overrides):
    data = {"model": model, "usage": {"prompt_tokens": 200, "completion_tokens": 8},
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"action": action})}}],
            **overrides}
    return HttpResponse(200, json_bytes(data))


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "capture.sqlite3"
        self.calls = []
        self.prestart = lambda: START - STEP

    def initialize(self, config=CONFIG):
        forward.register(self.path, {**plan(), "model_id": config.model, "prompt_sha256": hash_bytes(PROMPT)},
                         clock=self.prestart)
        collector.configure(self.path, config, PROMPT, clock=self.prestart)

    def stub(self, *args):
        self.calls.append(args)
        return response()

    def capture(self, slot=0, **kwargs):
        return collector.collect(self.path, kwargs.pop("packet", packet(slot)), kwargs.pop("prompt", PROMPT), KEY,
                                 clock=kwargs.pop("clock", receipt(slot)), transport=kwargs.pop("transport", self.stub),
                                 **kwargs)

    def test_collector_replay_and_strict_request(self):
        self.initialize()
        for slot in range(N):
            row = self.capture(slot)
            self.assertEqual((row["state"], row["proposal"], row["estimated_cost_nano_usd"]),
                             ("captured", "defer", 10800))
            self.assertEqual(row["request_sha256"], hash_bytes(self.calls[-1][3]))
        host, path, headers, body, _, _ = self.calls[0]
        self.assertEqual((host, path), ("api.openai.com", "/v1/chat/completions"))
        self.assertEqual(headers["Authorization"], "Bearer " + KEY)
        request = json.loads(body)
        self.assertEqual(request["messages"][0]["content"], PROMPT.decode())
        self.assertEqual(json.loads(request["messages"][1]["content"]), packet(0))
        self.assertEqual(request["response_format"]["json_schema"]["schema"], collector.SCHEMA)
        self.assertEqual(collector.audit(self.path)["attempts"][0]["state"], "captured")
        self.assertNotIn(KEY.encode(), self.path.read_bytes())
        out = forward.export(self.path)
        self.assertEqual(out, forward.export(self.path))
        csv, comparison_spec, gate_spec = (self.root / name for name in
                                           ("bars.csv", "comparison-spec.json", "shadow-spec.json"))
        with zipfile.ZipFile(io.BytesIO(out)) as archive:
            for path in (csv, comparison_spec, gate_spec):
                path.write_bytes(archive.read(path.name))
            evidence = json.loads(archive.read("evidence.json"))
        bars, digest = read_bars(csv)
        for module, spec_path, evaluate_fn in (
            ("apps.agents.lab", comparison_spec, compare),
            ("apps.agents.lab_gate", gate_spec, evaluate),
        ):
            command = [sys.executable, "-m", module, "run", "--bars", str(csv), "--spec", str(spec_path)]
            replayed = subprocess.check_output(command, timeout=10)
            expected = evaluate_fn(bars, digest, json.loads(spec_path.read_bytes()))
            self.assertEqual(json.loads(replayed), expected)
            self.assertEqual(replayed, subprocess.check_output(command, timeout=10))
        self.assertEqual(len(self.calls), N)
        self.assertEqual(evidence["reported_total_cost_usd"], "0.0001296")
        self.assertEqual(evidence["rows"][0]["observation"]["bar_close"], packet(0)["bar_close"])

    def test_openrouter_captures_on_pinned_route_without_affecting_agent_gateway(self):
        raw = {**asdict(CONFIG), "provider": "openrouter", "model": collector.OPENROUTER_MODEL}
        with self.assertRaises(ValueError):
            ModelConfig(**raw)
        with self.assertRaises(ValueError):
            collector._model_config({**raw, "model": "openai/gpt-5.4-nano"})
        self.initialize(collector._model_config(raw))

        def transport(*args):
            self.calls.append(args)
            return response(
                "openai/gpt-5.4-nano", provider="OpenAI",
                usage={"prompt_tokens": 200, "completion_tokens": 8, "cost": 0.0000108},
            )

        row = self.capture(transport=transport)
        self.assertEqual((row["state"], row["provider"], row["model"]),
                         ("captured", "openrouter", collector.OPENROUTER_MODEL))
        host, path, headers, body, _, _ = self.calls[0]
        self.assertEqual((host, path), ("openrouter.ai", "/api/v1/chat/completions"))
        self.assertEqual(headers["Authorization"], "Bearer " + KEY)
        request = json.loads(body)
        self.assertEqual(request["model"], collector.OPENROUTER_MODEL)
        self.assertEqual(request["max_tokens"], CONFIG.output_token_cap)
        self.assertEqual(request["service_tier"], "default")
        self.assertEqual(request["provider"], {
            "only": ["openai"], "allow_fallbacks": False, "require_parameters": True,
            "max_price": {"prompt": 0.05, "completion": 0.1, "request": 0},
        })
        self.assertTrue(request["response_format"]["json_schema"]["strict"])
        self.assertNotIn(KEY.encode(), self.path.read_bytes())

    def test_openrouter_rejects_wrong_route_model_or_cost_without_resend(self):
        config = collector._model_config({
            **asdict(CONFIG), "provider": "openrouter", "model": collector.OPENROUTER_MODEL,
        })
        cases = (
            ("Azure", config.model, 0, "provider_mismatch"),
            ("OpenAI", "openai/other-model", 0, "model_mismatch"),
            ("OpenAI", config.model, None, "cost_missing"),
            ("OpenAI", config.model, 0.1, "cost_invalid_or_exceeded"),
            ("OpenAI", config.model, 0.0002, "cost_invalid_or_exceeded"),
            ("OpenAI", config.model, 0.000010802, "cost_invalid_or_exceeded"),
        )
        for index, (provider, model, cost, failure) in enumerate(cases):
            with self.subTest(failure=failure, cost=cost):
                self.path = self.root / f"rejected-{index}.sqlite3"
                self.initialize(config)
                fake = response(model, provider=provider,
                                usage={"prompt_tokens": 200, "completion_tokens": 8, "cost": cost})
                result = self.capture(transport=lambda *args, reply=fake: reply)
                self.assertEqual((result["state"], result["failure"]), ("failed", failure))
                self.assertEqual(forward.status(self.path, clock=receipt(0))["captured"], 0)
                with self.assertRaisesRegex(InvalidInput, "already attempted"):
                    self.capture()

    def test_openrouter_cost_allows_rounding_and_discounts(self):
        config = collector._model_config({
            **asdict(CONFIG), "provider": "openrouter", "model": collector.OPENROUTER_MODEL,
        })
        for index, cost in enumerate((0.000010801, 0.00001, 0)):
            with self.subTest(cost=cost):
                self.path = self.root / f"accepted-{index}.sqlite3"
                self.initialize(config)
                fake = response(config.model, provider="OpenAI",
                                usage={"prompt_tokens": 200, "completion_tokens": 8, "cost": cost})
                result = self.capture(transport=lambda *args, reply=fake: reply)
                self.assertEqual((result["state"], result["estimated_cost_nano_usd"]), ("captured", 10_800))

    def test_no_network_for_early_wrong_input_or_manual_override(self):
        self.initialize()
        for kwargs in ({"clock": self.prestart}, {"packet": packet(1)}, {"prompt": b'wrong'},
                       {"packet": {**packet(0), "symbol": "FUTURE"}}, {"packet": {**packet(0), "open": "NaN"}}):
            with self.subTest(kwargs=kwargs), self.assertRaises(InvalidInput):
                self.capture(**kwargs)
        with self.assertRaisesRegex(InvalidInput, "manual records"):
            forward.record(self.path, proposal(0), clock=receipt(0))
        self.assertEqual(self.calls, [])
        self.assertEqual(collector.audit(self.path)["attempts"], [])

    def test_concurrent_attempt_is_not_resent(self):
        self.initialize()
        started, release = threading.Event(), threading.Event()

        def inflight(*args):
            started.set()
            release.wait(5)
            return self.stub(*args)

        rows = []
        worker = threading.Thread(target=lambda: rows.append(self.capture(transport=inflight)))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            with self.assertRaisesRegex(InvalidInput, "already attempted"):
                self.capture()
            self.assertEqual(collector.audit(self.path)["attempts"][0]["state"], "reserved")
        finally:
            release.set()
            worker.join()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(rows[0]["state"], "captured")

    def test_rolled_back_configuration_never_allows_an_inflight_collect(self):
        forward.register(self.path, {**plan(), "model_id": CONFIG.model, "prompt_sha256": hash_bytes(PROMPT)},
                         clock=self.prestart)
        paused, release, collect_started = threading.Event(), threading.Event(), threading.Event()
        stamps = iter((START - STEP, START))

        def configure_clock():
            value = next(stamps)
            if value == START:
                paused.set()
                if not release.wait(5):
                    raise AssertionError("configuration not released")
            return value

        setup_errors, capture_errors = [], []

        def configure():
            try:
                collector.configure(self.path, CONFIG, PROMPT, clock=configure_clock)
            except InvalidInput as exc:
                setup_errors.append(str(exc))

        def collect():
            collect_started.set()
            try:
                self.capture()
            except InvalidInput as exc:
                capture_errors.append(str(exc))

        setup = threading.Thread(target=configure)
        capturing = threading.Thread(target=collect)
        setup.start()
        try:
            self.assertTrue(paused.wait(2))
            capturing.start()
            self.assertTrue(collect_started.wait(2))
        finally:
            release.set()
            setup.join(timeout=5)
            if capturing.ident is not None:
                capturing.join(timeout=5)
        self.assertEqual(setup_errors, ["first bar opened before collector configuration"])
        self.assertEqual(capture_errors, ["configure this journal before collecting"])
        self.assertEqual(self.calls, [])
        self.assertEqual(forward.status(self.path, clock=receipt(0))["captured"], 0)

    def test_process_death_leaves_reservation_and_never_resends(self):
        self.initialize()
        code = """
import os, sys
from pathlib import Path
from apps.agents.lab_collector import collect
from apps.agents.tests.test_lab_collector import packet, receipt, PROMPT, KEY
collect(Path(sys.argv[1]), packet(0), PROMPT, KEY, clock=receipt(0), transport=lambda *a: os._exit(47))
"""
        process = subprocess.run([sys.executable, "-c", code, str(self.path)], check=False, timeout=10)
        self.assertEqual(process.returncode, 47)
        self.assertEqual(forward.status(self.path, clock=receipt(0))["captured"], 0)
        self.assertEqual(collector.audit(self.path)["attempts"][0]["state"], "reserved")
        with self.assertRaisesRegex(InvalidInput, "already attempted"):
            self.capture()
        self.assertEqual(self.calls, [])

    def test_failures_do_not_create_actions(self):
        cases = [
            (lambda *a: response(action="sell"), "invalid_response"),
            (lambda *a: response(choices=[{
                "finish_reason": "stop", "message": {"refusal": "test refusal"},
            }]), "refused"),
            (lambda *a: response(usage={"prompt_tokens": 9000, "completion_tokens": 8}), "usage_exceeded"),
            (lambda *a: response(model="other"), "model_mismatch"),
            (lambda *a: HttpResponse(429, b'throttled'), "rate_limited"),
            (lambda *a: HttpResponse(200, b'x' * 32769), "response_too_large"),
        ]
        for transport, failure in cases:
            with self.subTest(failure=failure):
                self.path = self.root / (failure + ".sqlite3")
                self.initialize()
                row = self.capture(transport=transport)
                self.assertEqual((row["state"], row["failure"]), ("failed", failure))
                self.assertNotIn("proposal", row)
                self.assertEqual(collector.audit(self.path)["attempts"], [row])
                with self.assertRaisesRegex(InvalidInput, "already attempted"):
                    self.capture()
                with self.assertRaisesRegex(InvalidInput, "incomplete"):
                    forward.export(self.path)

    def test_transport_failures_are_distinguished_without_leaking_details(self):
        for exc, category in ((OSError(KEY), "provider_error"), (RuntimeError(KEY), "unexpected_transport_error")):
            with self.subTest(category=category):
                self.path = self.root / (category + ".sqlite3")
                self.initialize()

                def transport(*args, exc=exc):
                    raise exc

                row = self.capture(transport=transport)
                self.assertEqual(row["failure"], category)
                self.assertNotIn(KEY.encode(), self.path.read_bytes())
                self.assertNotIn(KEY, json.dumps(collector.audit(self.path)))
                self.assertNotIn("proposal", row)

    def test_clock_regression_and_expired_slot_do_not_capture(self):
        self.initialize()
        with self.assertRaises(forward.SlotExpired):
            self.capture(clock=lambda: START + 2 * STEP)
        self.assertEqual(self.calls, [])
        now = receipt(0)()

        def transport(*args):
            nonlocal now
            now = START
            return response(action="buy")

        row = self.capture(clock=lambda: now, transport=transport)
        self.assertEqual(row["failure"], "clock_regressed")
        self.assertNotIn("proposal", row)
        self.assertEqual(forward.status(self.path, clock=receipt(0))["captured"], 0)

    def test_late_response_and_timeout(self):
        self.initialize()
        now = receipt(0)()

        def transport(*args):
            nonlocal now
            now = START + 2 * STEP
            return response(action="buy")

        self.assertEqual(self.capture(clock=lambda: now, transport=transport)["failure"], "expired")
        self.path = self.root / "timeout.sqlite3"
        self.initialize(replace(CONFIG, timeout_seconds=0.01))
        event = threading.Event()
        try:
            row = self.capture(transport=lambda *a: event.wait(5) and response())
            self.assertEqual(row["failure"], "timeout")
            self.assertIsNone(row["estimated_cost_nano_usd"])
        finally:
            event.set()

    def test_preflight_rejects_partial_budget_or_request_cap_without_sealing(self):
        forward.register(self.path, {**plan(), "model_id": CONFIG.model, "prompt_sha256": hash_bytes(PROMPT)},
                         clock=self.prestart)
        for config, reason in (
            (replace(CONFIG, max_calls=N - 1), "cover all"),
            (replace(CONFIG, max_reserved_nano_usd=N * CONFIG.reservation - 1), "cover all"),
            (replace(CONFIG, max_request_bytes=128), "request exceeds"),
            (replace(CONFIG, input_token_cap=256), "request exceeds"),
        ):
            with self.subTest(config=config), self.assertRaisesRegex(InvalidInput, reason):
                collector.configure(self.path, config, PROMPT, clock=self.prestart)
        collector.configure(self.path, CONFIG, PROMPT, clock=self.prestart)
        with self.assertRaisesRegex(InvalidInput, "already sealed"):
            collector.configure(self.path, replace(CONFIG, timeout_seconds=1), PROMPT, clock=self.prestart)
        self.capture()
        self.assertEqual(len(collector.audit(self.path)["attempts"]), 1)

    def test_anthropic_transport_accepts_only_the_lab_schema(self):
        self.initialize(replace(CONFIG, provider="anthropic", model="claude-fixture-20300101"))

        def transport(host, path, headers, body, *_):
            self.assertEqual((host, path), ("api.anthropic.com", "/v1/messages"))
            self.assertEqual(headers["x-api-key"], KEY)
            self.assertEqual(json.loads(body)["tools"][0]["input_schema"], collector.SCHEMA)
            return HttpResponse(200, json_bytes({
                "model": "claude-fixture-20300101", "stop_reason": "tool_use",
                "usage": {"input_tokens": 200, "output_tokens": 8},
                "content": [{"type": "tool_use", "name": collector.NAME, "input": {"action": "buy"}}],
            }))

        self.assertEqual(self.capture(transport=transport)["proposal"], "buy")

    def test_cli_register_configure_audit_and_reject_missing_key(self):
        future = "2050-01-01"
        config_path = self.root / "config.json"
        config_path.write_bytes(json_bytes(asdict(CONFIG)))
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_bytes(PROMPT)
        packet_path = self.root / "bar.json"
        packet_path.write_bytes(json_bytes(packet(0)))
        future_plan = {**plan(), "model_id": CONFIG.model, "prompt_sha256": hash_bytes(PROMPT)}
        for key in ("start", "end"):
            future_plan[key] = future + future_plan[key][10:]
        forward.register(self.path, future_plan)
        cmd = [sys.executable, "-m", "apps.agents.lab_collector"]

        def launch(command, *args, check=True):
            env = {k: v for k, v in os.environ.items() if k != "QBT_LAB_MODEL_API_KEY"}
            return subprocess.run([*cmd, command, "--journal", str(self.path), *map(str, args)],
                                  check=check, env=env, capture_output=True, timeout=10)

        launch("configure", "--prompt", prompt_path, "--config", config_path)
        self.assertEqual(json.loads(launch("audit").stdout)["attempts"], [])
        failed = launch("collect", "--prompt", prompt_path, "--input", packet_path, check=False)
        self.assertEqual(failed.returncode, 2)
        self.assertIn(b"credential is missing", failed.stderr)
