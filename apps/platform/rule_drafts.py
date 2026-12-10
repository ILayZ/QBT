"""Generate review-only rule documents from explicitly configured providers."""

import asyncio
import ipaddress
import json
import os
import re
import threading
from collections import OrderedDict, deque
from pathlib import Path
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit

import httpx2
from starlette.concurrency import run_in_threadpool

import rule_draft_budget

MAX_COMPLETION_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
TIMEOUT = 30
SMA_CROSS = """{
  "schema": "qbt.rule/1", "name": "SmaCross", "revision": 1, "position": "single",
  "entry": {"amount": 100, "when": {"op": "gt", "left": {"op": "field", "field": "close"},
     "right": {"op": "indicator", "spec": {"indicator": "sma", "period": 20}}}},
  "exit": {"when": {"op": "lt", "left": {"op": "field", "field": "close"},
     "right": {"op": "indicator", "spec": {"indicator": "sma", "period": 20}}}}
}"""
FENCE = re.compile(r"\A```(?:json)?[ \t]*\r?\n(.*?)\r?\n```\Z", re.IGNORECASE | re.DOTALL)


class Provider(Protocol):
    async def complete(self, system: str, user: str, *, timeout: float) -> str: ...


class ProviderError(Exception):
    pass


class StubProvider:
    def __init__(self, responses):
        self.responses = deque(responses)

    async def complete(self, system, user, *, timeout):
        try:
            return self.responses.popleft()
        except IndexError:
            raise ProviderError("No test response available") from None


def is_loopback(host):
    if host in {"localhost", "localhost."}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class OpenAICompatibleProvider:
    def __init__(self, url, model, key):
        parts = urlsplit(url)
        loopback_http = parts.scheme == "http" and is_loopback(parts.hostname)
        if key and parts.scheme != "https" and not loopback_http:
            raise ValueError("A remote rule draft provider needs HTTPS when using an API key")
        self.url = url.rstrip("/") + "/chat/completions"
        self.model = model
        self.key = key
        # A local cleartext connection must not be sent through an environment-configured proxy.
        self.trust_env = not loopback_http

    async def complete(self, system, user, *, timeout):
        raw, _ = await self.complete_with_usage(system, user, timeout=timeout)
        if raw is None:
            raise ProviderError("Invalid provider response")
        return raw

    async def complete_with_usage(self, system, user, *, timeout, max_output_tokens=None):
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if max_output_tokens is not None:
            body.update(max_completion_tokens=max_output_tokens, n=1)
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        try:
            # One deadline bounds the entire exchange, including headers and all body reads.
            async with asyncio.timeout(timeout), httpx2.AsyncClient(
                follow_redirects=False, timeout=timeout, trust_env=self.trust_env,
            ) as client, client.stream("POST", self.url, json=body, headers=headers) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(chunk) > MAX_RESPONSE_BYTES - len(data):
                        raise ProviderError("Response exceeds size limit")
                    data.extend(chunk)
            result = json.loads(data)
            if not isinstance(result, dict):
                raise TypeError
            try:
                raw = result["choices"][0]["message"]["content"]
            except (TypeError, KeyError, IndexError):
                raw = None
            return raw if isinstance(raw, str) else None, result.get("usage")
        except httpx2.TimeoutException:
            raise TimeoutError from None
        except (httpx2.HTTPError, httpx2.InvalidURL):
            raise ProviderError("Provider unavailable") from None
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            raise ProviderError("Invalid provider response") from None


class BudgetedProvider:
    def __init__(self, provider, project_id, budget):
        self.provider = provider
        self.project_id = project_id
        self.budget = budget

    async def complete(self, system, user, *, timeout):
        budget = self.budget
        if not budget.fits(system, user):
            raise rule_draft_budget.DraftRejected("input")
        call_id = await run_in_threadpool(rule_draft_budget.reserve, self.project_id, budget)
        try:
            raw, usage = await self.provider.complete_with_usage(
                system, user, timeout=timeout, max_output_tokens=budget.output_limit,
            )
        except (ProviderError, TimeoutError):
            await run_in_threadpool(rule_draft_budget.finish, self.project_id, call_id, "failed")
            raise
        # Cancellation/process death leaves a charged reservation, with no retry.
        receipt = budget.usage(usage)
        await run_in_threadpool(rule_draft_budget.finish, self.project_id, call_id, *receipt)
        if receipt[0] != "observed":
            raise ProviderError("Provider usage unavailable or outside the reserved bound")
        if raw is None:
            raise ProviderError("Invalid provider response")
        return raw


def route_budget(provider, *, shared_access):
    if not isinstance(provider, OpenAICompatibleProvider):
        return None
    budget = rule_draft_budget.configured_budget()
    if shared_access and budget is None:
        raise ValueError("Shared rule draft provider requires a durable quota")
    return budget


def configured_provider():
    stub = os.environ.get("QBT_LLM_STUB_FILE")
    if stub:
        return FileStubProvider(Path(stub)) if Path(stub).is_file() else None
    url, model = (os.environ.get(name, "").strip() for name in ("QBT_LLM_URL", "QBT_LLM_MODEL"))
    if not url or not model:
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or parts.port == 0):
            return None
        return OpenAICompatibleProvider(url, model, os.environ.get("QBT_LLM_API_KEY"))
    except ValueError:
        return None


class FileStubProvider:
    def __init__(self, path):
        self.path = path

    async def complete(self, system, user, *, timeout):
        return await run_in_threadpool(self._read)

    def _read(self):
        try:
            with self.path.open(encoding="utf-8") as file:
                return file.read(MAX_COMPLETION_BYTES + 1)
        except (OSError, UnicodeError):
            raise ProviderError("Test fixture unavailable") from None


class DraftLimit:
    def __init__(self):
        self.projects = OrderedDict()
        self.lock = threading.Lock()

    def take(self, project):
        with self.lock:
            now = monotonic()
            cutoff = now - 60
            while self.projects:
                _, oldest = next(iter(self.projects.items()))
                if oldest[-1] > cutoff:
                    break
                self.projects.popitem(last=False)
            times = self.projects.setdefault(project, deque())
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= 10:
                return False
            times.append(now)
            self.projects.move_to_end(project)
            return True


def reject_constant(_value):
    raise ValueError("Expected finite JSON numbers")


def strings(value):
    if not isinstance(value, list):
        return []
    return [s[:1000].encode("utf-8", "replace").decode("utf-8") for s in value[:10] if isinstance(s, str)]


def bounded_json(value, depth=0):
    if depth > 40:
        return False
    if isinstance(value, dict):
        return all(bounded_json(child, depth + 1) for child in value.values())
    if isinstance(value, list):
        return all(bounded_json(child, depth + 1) for child in value)
    return True


def unknown_operators(node, path, allowed):
    if not isinstance(node, dict):
        return
    operator = node.get("op")
    if isinstance(operator, str) and operator not in allowed:
        yield {"path": path + ".op", "message": "Unsupported rule operator: " + operator[:100]}
    for field in ("left", "right", "arg"):
        yield from unknown_operators(node.get(field), path + "." + field, allowed)
    if isinstance(node.get("args"), list):
        for index, child in enumerate(node["args"]):
            yield from unknown_operators(child, f"{path}.args[{index}]", allowed)


async def draft(provider, request_text, catalog, *, validate):
    system = (
        'Respond with one JSON object: {"document": <qbt.rule/1 object or null>, '
        '"assumptions": [<strings>], "questions": [<strings>]}. '
        "If needed, ask clarifying questions instead of inventing details. Use only the QBT catalog. "
        "A rule is data for human review, never code. Use revision 1.\nCatalog:\n"
        + json.dumps(catalog, separators=(",", ":")) + "\nSMA-cross example:\n" + SMA_CROSS
    )
    raw = await provider.complete(system, request_text, timeout=TIMEOUT)
    notes = {}
    try:
        if len(raw.encode("utf-8")) > MAX_COMPLETION_BYTES:
            raise ValueError("Completion exceeds size limit")
        content = raw.strip()
        fenced = FENCE.fullmatch(content)
        value = json.loads(fenced[1] if fenced else content, parse_constant=reject_constant)
        if not isinstance(value, dict) or "document" not in value:
            raise ValueError("Expected a draft object")
        document = value["document"]
        notes = {name: strings(value.get(name)) for name in ("assumptions", "questions")}
        if document is None and any(notes.values()):
            return {"document": None, **notes, "diagnostics": []}
        if not isinstance(document, dict) or not bounded_json(document):
            raise ValueError("Expected a bounded rule document")
        document["revision"] = 1
        # A JSON exponent can decode to infinity even when no Infinity literal was present.
        json.dumps(document, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return {"document": None, **notes,
                "diagnostics": [{"path": "", "message": "Provider returned malformed output"}],
                "raw": raw[:2000].encode("utf-8", "replace").decode("utf-8")}
    result = await run_in_threadpool(validate, document)
    diagnostics = result["errors"]
    if not result["valid"] and any(not item["path"] for item in diagnostics):
        allowed = {operator["op"] for operator in catalog["operators"]}
        specific = [
            error for item in ("entry", "exit") if isinstance(document.get(item), dict)
            for error in unknown_operators(document[item].get("when"), item + ".when", allowed)
        ]
        if specific:
            diagnostics = specific + diagnostics
    return {"document": document, **notes,
            "diagnostics": diagnostics, "valid": result["valid"]}
