"""One bounded model attempt per preregistered Agent Lab capture slot."""

import argparse
import http.client
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from . import lab_forward as forward
from . import model_gateway as gateway
from .lab import read_input
from .paper import InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal

MAX_PROMPT_BYTES = 16_384
ACTIONS = ("buy", "defer")
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"action": {"type": "string", "enum": list(ACTIONS)}},
    "required": ["action"],
}
NAME = "qbt_lab_decision"
FIELDS = {"feed_id", "symbol", "bar_open", "bar_close", "open", "close"}
OPENROUTER_MODEL = "openai/gpt-5.4-nano-20260317"
_OPENROUTER_CANONICAL = "openai/gpt-5.4-nano"


@dataclass(frozen=True)
class _OpenRouterConfig(gateway.ModelConfig):
    def __post_init__(self) -> None:
        if self.provider != "openrouter" or self.model != OPENROUTER_MODEL:
            raise ValueError("the Lab OpenRouter route requires its pinned GPT-5.4 Nano snapshot")
        self._validate_limits()


def _model_config(raw: dict) -> gateway.ModelConfig:
    if not isinstance(raw, dict):
        raise InvalidInput("collector config must be an object")
    cls = _OpenRouterConfig if raw.get("provider") == "openrouter" else gateway.ModelConfig
    return cls(**raw)


def _prompt_text(prompt: bytes) -> str:
    if not 0 < len(prompt) <= MAX_PROMPT_BYTES:
        raise InvalidInput("prompt is empty or too large")
    instruction = prompt.decode("utf-8")
    if not instruction.strip():
        raise InvalidInput("prompt is empty")
    return instruction


def _request_body(config: gateway.ModelConfig, instruction: str, observation: dict) -> bytes:
    body = gateway._request(config, json_bytes(observation).decode("ascii"),
                            instruction=instruction, schema=SCHEMA, name=NAME)
    if config.provider == "openrouter":
        request = load_json(body.decode("ascii"))
        request["max_tokens"] = request.pop("max_completion_tokens")
        request["reasoning"] = {"effort": "none"}
        request["provider"] = {
            "only": ["openai"],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                # Provider filters use USD per million tokens.
                "prompt": config.input_nano_usd_per_token / 1000,
                "completion": config.output_nano_usd_per_token / 1000,
                "request": 0,
            },
        }
        request["service_tier"] = "default"
        body = json_bytes(request)
    if len(body) > config.max_request_bytes or len(body) + 128 > config.input_token_cap:
        raise InvalidInput("request exceeds the configured byte or estimated input token cap")
    return body


def configure(
    path: Path, config: gateway.ModelConfig, prompt: bytes, *,
    clock: Callable[[], datetime] = forward._now,
) -> dict:
    """Freeze local request and budget settings before the first bar opens."""
    instruction = _prompt_text(prompt)
    body = json_bytes(asdict(config))
    with forward._connect(path) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        seal, origin = forward._get_registration(conn)
        plan = seal["plan"]
        start = forward._parse_stamp(plan["start"])
        if forward._clock_utc(clock) >= start:
            raise InvalidInput("configure before the first bar opens")
        if config.model != plan["model_id"] or hash_bytes(prompt) != plan["prompt_sha256"]:
            raise InvalidInput("model or prompt differs from registration")
        slots = forward._bar_size(plan)
        if config.max_calls < slots or slots * config.reservation > config.max_reserved_nano_usd:
            raise InvalidInput(f"budget must cover all {slots} registered slots")
        # UTC timestamps have fixed width, and canonical prices cannot exceed
        # 12 integer and 8 fraction digits (paper.FIXED_DECIMAL).
        max_price = "999999999999.99999999"
        _request_body(config, instruction, {
            "feed_id": plan["feed_id"], "symbol": plan["gate"]["lab_spec"]["symbol"],
            "bar_open": plan["start"], "bar_close": plan["end"],
            "open": max_price, "close": max_price,
        })
        if conn.execute("SELECT 1 FROM capture LIMIT 1").fetchone():
            raise InvalidInput("a capture already exists; collector cannot take over")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='collector_config'").fetchone():
            raise InvalidInput("collector configuration is already sealed")
        conn.execute("CREATE TABLE collector_config (id INTEGER PRIMARY KEY CHECK(id=1), body BLOB NOT NULL)")
        conn.execute("INSERT INTO collector_config VALUES (1, ?)", (body,))
        conn.execute("""CREATE TABLE collector_attempt (
            slot INTEGER PRIMARY KEY CHECK(slot>=0), receipt BLOB NOT NULL)""")
        # DDL and lock acquisition can span the start boundary; do not seal a late setup.
        if forward._clock_utc(clock) >= start:
            raise InvalidInput("first bar opened before collector configuration")
        conn.commit()
    return {"registration_sha256": origin, "config_sha256": hash_bytes(body)}


def _config(conn: sqlite3.Connection) -> tuple[gateway.ModelConfig, str]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='collector_config'").fetchone():
        raise InvalidInput("configure this journal before collecting")
    body, = conn.execute("SELECT body FROM collector_config WHERE id=1").fetchone()
    return _model_config(load_json(body.decode("ascii"))), hash_bytes(body)


def _cost_nano(config: gateway.ModelConfig, used_in: int, used_out: int) -> int:
    return used_in * config.input_nano_usd_per_token + used_out * config.output_nano_usd_per_token


def _exchange(
    config: gateway.ModelConfig, key: str, body: bytes, timeout: float, transport: gateway.Transport,
) -> tuple[str | None, int | None, int | None, str | None]:
    host, path = (("openrouter.ai", "/api/v1/chat/completions") if config.provider == "openrouter"
                  else gateway._ENDPOINTS[config.provider])
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if config.provider in ("openai", "openrouter"):
        headers["Authorization"] = "Bearer " + key
    else:
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})

    result = []
    end = time.monotonic() + timeout

    def send():
        try:
            remaining = end - time.monotonic()
            if remaining <= 0:
                result.append("timeout")
                return
            result.append(transport(host, path, headers, body, remaining, config.max_response_bytes))
        except TimeoutError:
            result.append("timeout")
        except (OSError, http.client.HTTPException):
            result.append("provider_error")
        except Exception:
            # Record an implementation fault without logging details that may contain credentials.
            result.append("unexpected_transport_error")

    worker = threading.Thread(target=send, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return None, None, None, "provider_error"
    worker.join(max(0, end - time.monotonic()))
    if worker.is_alive():
        return None, None, None, "timeout"
    response = result[0]
    if isinstance(response, str):
        return None, None, None, response
    if not isinstance(response, gateway.HttpResponse):
        return None, None, None, "unexpected_transport_error"
    if response.status != 200:
        return None, None, None, "rate_limited" if response.status == 429 else "provider_error"
    if len(response.body) > config.max_response_bytes:
        return None, None, None, "response_too_large"
    used_in = used_out = None
    try:
        data = load_json(response.body.decode("utf-8"))
        used_in, used_out = gateway._usage(config, data)
        if used_in > config.input_token_cap or used_out > config.output_token_cap:
            return None, used_in, used_out, "usage_exceeded"
        if config.provider == "openrouter" and data.get("provider") != "OpenAI":
            return None, used_in, used_out, "provider_mismatch"
        if config.provider == "openrouter":
            cost = data["usage"].get("cost")
            if type(cost) not in (int, float):
                return None, used_in, used_out, "cost_missing"
            billed = Decimal(str(cost))
            # Allow one nano-USD for provider rounding, but never exceed the reservation.
            ceiling = min(config.reservation, _cost_nano(config, used_in, used_out) + 1)
            if not billed.is_finite() or not 0 <= billed <= Decimal(ceiling).scaleb(-9):
                return None, used_in, used_out, "cost_invalid_or_exceeded"
        models = ((config.model, _OPENROUTER_CANONICAL) if config.provider == "openrouter" else (config.model,))
        if data.get("model") not in models:
            return None, used_in, used_out, "model_mismatch"
        answer = gateway._decode_envelope(config, data, NAME)
        if not isinstance(answer, dict) or set(answer) != {"action"} or answer["action"] not in ACTIONS:
            raise InvalidInput("unrecognized proposal")
        return answer["action"], used_in, used_out, None
    except gateway._ModelRefused:
        return None, used_in, used_out, "refused"
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return None, used_in, used_out, "invalid_response"


def collect(
    path: Path, raw: object, prompt: bytes, api_key: str, *,
    clock: Callable[[], datetime] = forward._now, transport: gateway.Transport = gateway._https_post,
) -> dict:
    observation = forward._object(raw, FIELDS, "collector observation")
    instruction = _prompt_text(prompt)
    if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]{1,2048}", api_key, re.ASCII):
        raise InvalidInput("model credential is missing or invalid")

    with forward._connect(path) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        seal, origin = forward._get_registration(conn)
        config, config_hash = _config(conn)
        plan = seal["plan"]
        if config.model != plan["model_id"] or hash_bytes(prompt) != plan["prompt_sha256"]:
            raise InvalidInput("model or prompt differs from registration")
        latest = conn.execute("SELECT slot, sha FROM capture ORDER BY slot DESC LIMIT 1").fetchone()
        slot, parent = (0, origin) if latest is None else (latest[0] + 1, latest[1])
        opening, closing, deadline = forward._bounds(plan, slot)
        started = forward._clock_utc(clock)
        if started >= deadline:
            raise forward.SlotExpired(f"slot {slot} expired; start a new experiment")
        if started < closing:
            raise InvalidInput("observation is not closed yet")
        expected = {"feed_id": plan["feed_id"], "symbol": plan["gate"]["lab_spec"]["symbol"],
                    "bar_open": forward._stamp(opening), "bar_close": forward._stamp(closing)}
        if any(observation[name] != value for name, value in expected.items()):
            raise InvalidInput("observation does not match the next registered closed bar")
        observed = {**expected, **{
            field: decimal_text(parse_decimal(observation[field], field, positive=True))
            for field in ("open", "close")
        }}
        body = _request_body(config, instruction, observed)
        if conn.execute("SELECT 1 FROM collector_attempt WHERE slot=?", (slot,)).fetchone():
            raise InvalidInput("slot already attempted; inspect the audit, do not retry")
        if slot >= config.max_calls or (slot + 1) * config.reservation > config.max_reserved_nano_usd:
            raise InvalidInput("model call or reservation budget exhausted")
        attempt = {
            "slot": slot, "state": "reserved", "started_at": forward._stamp(started),
            "provider": config.provider, "model": config.model, "config_sha256": config_hash,
            "request_sha256": hash_bytes(body), "reserved_nano_usd": config.reservation,
        }
        conn.execute("INSERT INTO collector_attempt VALUES (?, ?)", (slot, json_bytes(attempt)))
        conn.commit()

    remaining = (deadline - forward._clock_utc(clock)).total_seconds()
    action, used_in, used_out, failure = (
        _exchange(config, api_key, body, min(remaining, config.timeout_seconds), transport)
        if remaining > 0 else (None, None, None, "expired")
    )
    cost_nano = None if used_in is None or used_out is None else _cost_nano(config, used_in, used_out)
    with forward._connect(path) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        finished = forward._clock_utc(clock)
        if not failure and not started <= finished < deadline:
            failure = "expired" if finished >= deadline else "clock_regressed"
        attempt.update(state="failed" if failure else "captured", failure=failure,
                       finished_at=forward._stamp(finished), input_tokens=used_in,
                       output_tokens=used_out, estimated_cost_nano_usd=cost_nano)
        if not failure:
            # One recorder unit (10^-8 USD) is 10 nano-USD. Round up to that unit.
            units = (cost_nano + 9) // 10
            cost = f"{units // 100_000_000}.{units % 100_000_000:08d}"
            # Recorder derives and stores bar_close from the registered cadence and bar_open.
            packet = {**{field: plan[field] for field in forward.IDENTITY},
                      **{field: observed[field] for field in ("bar_open", "open", "close")},
                      "proposal": action, "cost_usd": cost}
            payload = json_bytes(forward._record_data(plan, slot, packet, finished, parent))
            digest = hash_bytes(payload)
            conn.execute("INSERT INTO capture VALUES (?, ?, ?)", (slot, payload, digest))
            attempt.update(proposal=action, record_sha256=digest)
        conn.execute("UPDATE collector_attempt SET receipt=? WHERE slot=?", (json_bytes(attempt), slot))
        conn.commit()
    return attempt


def audit(path: Path) -> dict:
    with forward._connect(path) as conn:
        conn.execute("BEGIN")
        _, origin = forward._get_registration(conn)
        _, config_hash = _config(conn)
        attempts = [load_json(row[0].decode("ascii"))
                    for row in conn.execute("SELECT receipt FROM collector_attempt ORDER BY slot")]
    return {"registration_sha256": origin, "config_sha256": config_hash, "attempts": attempts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("configure", "collect", "audit"):
        sub = commands.add_parser(name)
        sub.add_argument("--journal", type=Path, required=True)
        if name != "audit":
            sub.add_argument("--prompt", type=Path, required=True)
            sub.add_argument("--" + ("config" if name == "configure" else "input"), type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "audit":
            result = audit(args.journal)
        else:
            prompt = read_input(args.prompt, max_bytes=MAX_PROMPT_BYTES)
            if args.command == "configure":
                config = load_json(read_input(args.config, max_bytes=16_384).decode("utf-8"))
                result = configure(args.journal, _model_config(config), prompt)
            else:
                observation = load_json(read_input(args.input, max_bytes=4096).decode("utf-8"))
                result = collect(args.journal, observation, prompt, os.environ.get("QBT_LAB_MODEL_API_KEY", ""))
        print(json_bytes(result).decode("ascii"))
        if result.get("state") == "failed":
            parser.exit(3)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError) as error:
        parser.exit(2, f"Agent Lab collector: {str(error)!r}\n")


if __name__ == "__main__":
    main()
