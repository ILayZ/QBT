import math
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import quote
from uuid import uuid4

import httpx

_FORMATS = {"csv": "text/csv", "parquet": "application/vnd.apache.parquet"}
_RETRYABLE = {429, 502, 503, 504}
_RETRY_AFTER_STATUSES = {429, 503}
_MAX_RETRY_AFTER = 60.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _format_detail(detail, fallback: str) -> str:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                loc = item.get("loc")
                msg = item.get("msg")
                if isinstance(loc, (list, tuple)) and loc:
                    loc_str = ".".join(str(part) for part in loc)
                elif loc is not None and loc != "":
                    loc_str = str(loc)
                else:
                    loc_str = ""
                if loc_str and msg is not None:
                    parts.append(f"{loc_str}: {msg}")
                elif msg is not None:
                    parts.append(str(msg))
                else:
                    parts.append(str(item))
            else:
                parts.append(str(item))
        return "; ".join(parts) or fallback
    return str(detail)


def _parse_retry_after(header: str | None) -> float | None:
    if header is None:
        return None
    try:
        delay = float(header.strip())
    except ValueError:
        return None
    if not math.isfinite(delay):
        return None
    return min(max(0.0, delay), _MAX_RETRY_AFTER)


class QBTError(Exception):
    def __init__(self, status: int | None, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class RunFailed(QBTError):
    def __init__(self, run: dict):
        super().__init__(None, run.get("error") or f"Run {run['state']}")
        self.run = run
        self.error_class = run.get("error_class")


class UnsupportedServer(QBTError):
    pass


class Timeout(QBTError):
    pass


class Client:
    def __init__(self, base_url="http://127.0.0.1:8765", *, account_id=None,
                 token=None, project=None, timeout=30.0, retries=3,
                 backoff=0.5, transport=None, sleep=sleep, clock=monotonic,
                 allow_insecure: bool = False):
        if (account_id is None) != (token is None):
            raise ValueError("account_id and token must be supplied together")
        if retries < 0 or backoff < 0:
            raise ValueError("retries and backoff must be nonnegative")
        self._shared = account_id is not None
        url = httpx.URL(base_url)
        authenticated = self._shared or bool(url.userinfo)
        loopback_http = url.scheme == "http" and url.host in _LOOPBACK_HOSTS
        if authenticated:
            if url.scheme not in {"https", "http"} or not url.host:
                raise ValueError("Credentials require an absolute HTTPS or HTTP base URL")
            if url.scheme == "http" and not loopback_http and allow_insecure is not True:
                raise ValueError("Credentials require HTTPS for non-loopback hosts; "
                                 "allow_insecure=True explicitly permits cleartext HTTP")
        self._project = project
        self._retries = retries
        self._backoff = backoff
        self._sleep = sleep
        self._clock = clock
        self._options = None
        self._http = httpx.Client(
            base_url=url, timeout=timeout, transport=transport,
            # Keep credentialed loopback HTTP local even if an ambient proxy is configured.
            trust_env=not (authenticated and loopback_http),
            auth=(str(account_id), token) if self._shared else None,
        )

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _request(self, method, path, *, scoped=True, retry=True, params=None,
                 headers=None, deadline=None, **kwargs):
        params = dict(params or {})
        headers = dict(headers or {})
        if scoped and self._project is not None:
            params["project"] = str(self._project)
        if method not in {"GET", "HEAD"}:
            headers["X-QBT-Request"] = "1"
        attempts = self._retries + 1 if retry else 1
        for attempt in range(attempts):
            if deadline is not None:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise Timeout(None, f"Timed out polling {path}")
                limits = self._http.timeout.as_dict()
                kwargs["timeout"] = httpx.Timeout(**{
                    name: remaining if value is None else min(remaining, value)
                    for name, value in limits.items()
                })
            retry_after = None
            try:
                response = self._http.request(
                    method, path, params=params, headers=headers, **kwargs,
                )
            except httpx.TransportError as error:
                if deadline is not None and self._clock() >= deadline:
                    raise Timeout(None, f"Timed out polling {path}") from error
                if attempt + 1 == attempts:
                    raise QBTError(None, str(error)) from error
            else:
                if response.is_success:
                    return response
                if response.status_code not in _RETRYABLE or attempt + 1 == attempts:
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    detail = body.get("detail", response.text) if isinstance(body, dict) else response.text
                    raise QBTError(response.status_code, _format_detail(detail, response.text))
                if response.status_code in _RETRY_AFTER_STATUSES:
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = self._backoff * 2**attempt if retry_after is None else retry_after
            if deadline is not None:
                delay = min(delay, max(0, deadline - self._clock()))
            self._sleep(delay)

    def run_options(self) -> dict:
        if self._options is None:
            options = self._request("GET", "/v1/run-options", scoped=False).json()
            self._check_version(options.get("strategy_catalog") or {}, "strategy catalog")
            self._options = options
        return self._options

    @staticmethod
    def _check_version(document, name):
        version = document.get("version")
        if version != 1:
            raise UnsupportedServer(None, f"Unsupported {name} version {version!r}; expected 1")

    def upload_dataset(self, data, *, format=None, symbol=None, quote_currency=None) -> dict:
        is_bytes = isinstance(data, bytes)
        path = None if is_bytes else Path(data)
        if format is None and path is not None:
            resolved = path.suffix.removeprefix(".").lower()
        elif isinstance(format, str):
            resolved = format.lower()
        else:
            resolved = format
        if resolved not in _FORMATS:
            raise ValueError("Dataset format must be csv or parquet")
        content = data if is_bytes else path.read_bytes()
        params = {name: value for name, value in
                  (("symbol", symbol), ("quote_currency", quote_currency)) if value is not None}
        return self._request("POST", "/v1/datasets", params=params, content=content,
                             headers={"Content-Type": _FORMATS[resolved]}).json()

    def submit_run(self, dataset_id: str, options: dict | None = None, *,
                   windows=None, origin_run_id=None, idempotency_key: str | None = None) -> dict:
        key = str(uuid4()) if idempotency_key is None else idempotency_key
        body = {"dataset": dataset_id, "options": {} if options is None else options}
        if windows is not None:
            body["windows"] = windows
        if origin_run_id is not None:
            body["origin_run_id"] = str(origin_run_id)
        run = self._request("POST", "/v1/runs", json=body,
                            headers={"Idempotency-Key": key}).json()
        return {**run, "idempotency_key": key}

    @staticmethod
    def _run_path(run_id):
        return "/v1/runs/" + quote(str(run_id), safe="")

    def _get_run(self, run_id, *, deadline=None):
        run = self._request("GET", self._run_path(run_id), deadline=deadline).json()
        spec = run.get("resolved_spec")
        if spec is not None:
            self._check_version(spec, "resolved spec")
        return run

    def get_run(self, run_id) -> dict:
        return self._get_run(run_id)

    def wait(self, run_id, *, timeout=600.0, poll=1.0) -> dict:
        if timeout < 0 or poll <= 0:
            raise ValueError("timeout must be nonnegative and poll must be positive")
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            run = self._get_run(run_id, deadline=deadline)
            if run["state"] == "succeeded":
                return run
            if run["state"] in {"failed", "cancelled"}:
                raise RunFailed(run)
            self._sleep(min(poll, max(0, deadline - self._clock())))
        raise Timeout(None, f"Timed out waiting for run {run_id}")

    def cancel(self, run_id) -> dict:
        return self._request("POST", self._run_path(run_id) + "/cancel").json()

    def repeat(self, run_id) -> dict:
        # The server creates a new run for each repeat request.
        return self._request("POST", self._run_path(run_id) + "/repeat", retry=False).json()

    def download_artifact(self, run_id, name, path=None) -> bytes:
        endpoint = self._run_path(run_id) + "/artifacts/" + quote(name, safe="")
        data = self._request("GET", endpoint).content
        if path is not None:
            Path(path).write_bytes(data)
        return data
