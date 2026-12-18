import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg import Error as DatabaseError
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    Tag,
    create_model,
    field_validator,
    model_validator,
)
from starlette.concurrency import run_in_threadpool

import object_storage as storage
import rule_draft_budget
import rule_drafts
from cli_environment import cli_environment
from datasets import DATASET_COLUMNS, DATASET_FIELDS, DatasetError, dataset_metadata, store_dataset
from migrations import MIGRATIONS
from observability import REGISTRY, log_http, request_id, route_label
from projects import AccountID, ProjectID, router
from shared import (
    ARTIFACTS,
    BINARY,
    DATASET_LABEL_PATTERN,
    LOCAL_PROJECT_ID,
    MAX_DATASET_BYTES,
    access_mode,
    build_id,
    configure_logging,
    connect,
    database_pool,
    initialize_runtime,
    max_search_trials,
    option_flags,
    project_quotas,
)

LOGGER = logging.getLogger("qbt.api")
MAX_BYTES = MAX_DATASET_BYTES
DATASET_FORMATS = {
    "text/csv": "csv",
    "application/vnd.apache.parquet": "parquet",
}
PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}
UI_CONTENT_SECURITY_POLICY = "default-src 'self'; frame-ancestors 'none'"
DatasetID = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
DatasetLabel = Annotated[str | None, Query(pattern=DATASET_LABEL_PATTERN)]


CLI_SLOT_TIMEOUT_SECONDS = 5
MAX_RULE_DOCUMENT_BYTES = 64 * 1024


def cli_concurrency():
    try:
        size = int(os.environ.get("QBT_API_CLI_CONCURRENCY", "2"))
    except ValueError:
        size = 0
    if size < 1:
        raise ValueError("QBT_API_CLI_CONCURRENCY must be a positive integer")
    return size


CLI_SLOTS = threading.BoundedSemaphore(cli_concurrency())


@contextmanager
def cli_slot():
    if not CLI_SLOTS.acquire(timeout=CLI_SLOT_TIMEOUT_SECONDS):
        raise HTTPException(503, "QBT is busy; retry shortly", headers={"Retry-After": "5"})
    try:
        yield
    finally:
        CLI_SLOTS.release()


def validate_rule_document(document):
    try:
        encoded = json.dumps(document, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError) as error:
        raise HTTPException(422, "Rule document must contain JSON values") from error
    if len(encoded) > MAX_RULE_DOCUMENT_BYTES:
        raise HTTPException(413, "Rule document exceeds 64 KiB")
    if document.get("schema") != "qbt.rule/1":
        message = "Rule document schema must be 'qbt.rule/1'"
        return {"valid": False, "errors": [{"path": "schema", "message": message}], "warm_up": None}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "rule.json"
        path.write_bytes(encoded)
        try:
            with cli_slot():
                result = subprocess.run(
                    [str(BINARY), "validate-rule", "--input", str(path)],
                    capture_output=True, timeout=30, env=cli_environment(),
                )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(503, "Rule validation timed out") from exc
    if result.returncode not in (0, 1):
        raise HTTPException(503, "Rule validator unavailable")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise HTTPException(503, "Rule validator returned an invalid response") from exc


def rule_error_location(path):
    return [int(part) if part.isdigit() else part for part in re.findall(r"[^.\[\]]+", path)]


def load_strategy_catalog():
    build = build_id()
    result = subprocess.run([str(BINARY), "strategies", "--json"], check=True, capture_output=True,
                            timeout=10, env=cli_environment())
    catalog = json.loads(result.stdout)
    if catalog["version"] != 1 or build != build_id():
        raise RuntimeError("QBT binary changed or provided an unsupported strategy catalog")
    return build, catalog


BUILD, STRATEGY_CATALOG = load_strategy_catalog()
COMPARISON_ID = STRATEGY_CATALOG["comparison_id"]
USER_RULE = STRATEGY_CATALOG["user_rule_id"]
STRATEGY_IDS = tuple(strategy["id"] for strategy in STRATEGY_CATALOG["strategies"]) + (USER_RULE, COMPARISON_ID)
STRATEGY_ALIASES = {
    name.lower(): strategy["id"]
    for strategy in STRATEGY_CATALOG["strategies"]
    for name in (strategy["id"], *strategy["aliases"])
}
STRATEGY_ALIASES[COMPARISON_ID.lower()] = COMPARISON_ID
STRATEGY_ENTRY_DEFAULTS = {
    strategy["id"]: parameter["default"]
    for strategy in STRATEGY_CATALOG["strategies"]
    for parameter in strategy["fixed_parameters"]
    if parameter["id"] == "default_entry_amount"
}
TUNABLE_PARAMETERS = {
    strategy["id"]: {parameter["id"]: parameter for parameter in strategy["tunable_parameters"]}
    for strategy in STRATEGY_CATALOG["strategies"]
}


class BarRule(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    revision: int = Field(strict=True, ge=1, le=4294967295)
    buy_when: Literal["close_above_open", "close_below_open"]
    amount: float = Field(strict=True, gt=0)


def check_rule_document(value):
    if value.get("schema") != "qbt.rule/1":
        raise ValueError("Rule document schema must be 'qbt.rule/1'")
    try:
        size = len(json.dumps(value, separators=(",", ":"), allow_nan=False).encode())
    except (TypeError, ValueError) as error:
        raise ValueError("Rule document must contain JSON values") from error
    if size > MAX_RULE_DOCUMENT_BYTES:
        raise ValueError("Rule document exceeds 64 KiB")
    return value


def rule_kind(value):
    return "document" if isinstance(value, dict) and "schema" in value else "bar_rule"


RuleDocument = Annotated[dict[str, Any], AfterValidator(check_rule_document)]
Rule = Annotated[
    Annotated[BarRule, Tag("bar_rule")] | Annotated[RuleDocument, Tag("document")],
    Discriminator(rule_kind),
]


class ExecutionOptions(BaseModel):
    rule: Rule | None = None
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    params: dict[str, StrictInt | StrictFloat | StrictStr] = Field(default_factory=dict)
    capital: float = Field(default=10000, gt=0)
    daily_limit: float | None = Field(default=None, gt=0)
    min_notional: float | None = Field(default=None, gt=0)
    limit_includes_fees: bool = False
    fee: float = Field(default=0.001, ge=0, lt=1)
    slippage: float = Field(default=0.0005, ge=0, lt=1)
    risk_free: float = 0.03

    @model_validator(mode="after")
    def validate_rule_selection(self):
        if (self.strategy == USER_RULE) != (self.rule is not None):
            raise ValueError("Select UserRule and provide its definition together")
        if self.rule and self.order_amount is not None:
            raise ValueError("Set amount in the rule definition")
        strategies = STRATEGY_CATALOG["strategies"]
        if self.strategy == COMPARISON_ID:
            applicable = {
                parameter["id"]: parameter
                for strategy in strategies
                for parameter in strategy["tunable_parameters"]
            }
            selected = strategies
        else:
            selected = [strategy for strategy in strategies if strategy["id"] == self.strategy]
            applicable = TUNABLE_PARAMETERS.get(self.strategy, {})
        for key, value in self.params.items():
            parameter = applicable.get(key)
            if parameter is None:
                if key not in {item["id"] for strategy in strategies for item in strategy["tunable_parameters"]}:
                    raise ValueError(f"Unknown strategy parameter '{key}'")
                raise ValueError(f"Strategy '{self.strategy}' does not declare parameter '{key}'")
            if parameter["type"] == "integer":
                valid_type = type(value) is int
            elif parameter["type"] == "number":
                valid_type = type(value) in (int, float) and math.isfinite(value)
            else:
                valid_type = isinstance(value, str) and value in parameter.get("allowed_values", [])
            if not valid_type:
                raise ValueError(f"Invalid {parameter['type']} value for strategy parameter '{key}'")
            bounds = (
                ("minimum", lambda actual, bound: actual >= bound),
                ("maximum", lambda actual, bound: actual <= bound),
                ("exclusive_minimum", lambda actual, bound: actual > bound),
                ("exclusive_maximum", lambda actual, bound: actual < bound),
            )
            if parameter["type"] != "enum":
                for bound_name, test in bounds:
                    bound = parameter.get(bound_name)
                    if bound is not None and not test(value, bound):
                        comparator = {
                            "minimum": "at least", "maximum": "at most",
                            "exclusive_minimum": "greater than", "exclusive_maximum": "less than",
                        }[bound_name]
                        raise ValueError(f"Strategy parameter '{key}' must be {comparator} {bound}")
            if self.strategy == COMPARISON_ID and not any(key in TUNABLE_PARAMETERS[item["id"]] for item in selected):
                raise ValueError(f"No compared strategy declares parameter '{key}'")
        return self

    @field_validator("strategy", mode="before", check_fields=False)
    @classmethod
    def canonical_strategy(cls, value):
        if isinstance(value, str) and value.isascii():
            return STRATEGY_ALIASES.get(value.lower(), value)
        return value


def parameter_field(parameter):
    value_type = int if parameter["type"] == "integer" else float
    default = parameter["default"]
    return (value_type | None if default is None else value_type), Field(
        default=default,
        description=parameter["description"],
        ge=parameter.get("minimum"),
        le=parameter.get("maximum"),
        gt=parameter.get("exclusive_minimum"),
        lt=parameter.get("exclusive_maximum"),
    )


Options = create_model(
    "Options",
    __base__=ExecutionOptions,
    strategy=(Literal[STRATEGY_IDS], STRATEGY_CATALOG["default_strategy"]),
    **{parameter["id"]: parameter_field(parameter) for parameter in STRATEGY_CATALOG["parameters"]},
)


Months = Annotated[int, Field(strict=True, ge=1, le=4294967295)]


class Windows(BaseModel):
    model_config = ConfigDict(extra="forbid")
    train_months: Months
    test_months: Months
    step_months: Months


class SearchRange(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start: StrictInt | StrictFloat
    stop: StrictInt | StrictFloat
    step: StrictInt | StrictFloat


class SearchDomain(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: StrictStr = Field(min_length=1, max_length=64)
    values: list[StrictInt | StrictFloat | StrictStr] | None = Field(default=None, max_length=10_000)
    range: SearchRange | None = None


class SearchGrid(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchRandom(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seed: Annotated[int, Field(strict=True, ge=0, le=2**64 - 1)]
    samples: Annotated[int, Field(strict=True, ge=1)]


class SearchMethod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grid: SearchGrid | None = None
    random: SearchRandom | None = None

    @model_validator(mode="after")
    def one_method(self):
        if (self.grid is None) == (self.random is None):
            raise ValueError("Select exactly one search method: grid or random")
        return self


class SearchObjective(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metric: Literal["total_return", "cagr", "sharpe_ratio", "sortino_ratio", "calmar_ratio",
                    "max_drawdown", "ulcer_index", "win_rate", "final_value"]
    direction: Literal["maximize", "minimize"]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    space: list[SearchDomain] = Field(min_length=1, max_length=32)
    method: SearchMethod = Field(default_factory=lambda: SearchMethod(grid=SearchGrid()))
    objective: SearchObjective
    max_trials: Annotated[int, Field(strict=True, ge=1)] | None = None


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: DatasetID
    options: Options = Field(default_factory=Options)
    windows: Windows | None = None
    search: SearchRequest | None = None
    origin_run_id: UUID | None = None
    synthetic: bool = False


def allowed_hosts():
    value = os.environ.get("QBT_ALLOWED_HOSTS", "127.0.0.1,localhost,[::1]")
    return {host.strip().lower() for host in value.split(",") if host.strip()}


def host_name(value):
    if value.startswith("["):
        return value[:value.find("]") + 1]
    return value.split(":", 1)[0]


@asynccontextmanager
async def lifespan(app):
    configure_logging(LOGGER)
    with database_pool(default_max=8, connect_timeout=3):
        initialize_runtime("qbt_api")
        app.state.shared_access = access_mode()
        app.state.allowed_hosts = allowed_hosts()
        app.state.project_quotas = project_quotas(app.state.shared_access)
        app.state.max_search_trials = max_search_trials()
        app.state.build = BUILD
        app.state.rule_draft_limit = rule_drafts.DraftLimit()
        yield


app = FastAPI(title="QBT platform", lifespan=lifespan)
app.include_router(router)


@app.exception_handler(DatasetError)
async def dataset_error(_request, error):
    return JSONResponse({"detail": error.detail}, status_code=error.status, headers=error.headers)


@app.exception_handler(OperationalError)
async def database_unavailable(_request, _error):
    return JSONResponse({"detail": "Database unavailable"}, status_code=503, headers=PRIVATE_HEADERS)


@app.exception_handler(storage.StorageError)
async def storage_unavailable(_request, _error):
    return JSONResponse({"detail": "Object storage unavailable"}, status_code=503, headers=PRIVATE_HEADERS)


@app.middleware("http")
async def private_responses(request, call_next):
    host = host_name(request.headers.get("host", "").lower())
    if not request.app.state.shared_access and host not in request.app.state.allowed_hosts:
        response = JSONResponse({"detail": "Host not allowed"}, status_code=400)
    else:
        response = await call_next(request)
    return response_headers(request, response)


def response_headers(request, response, *, private=False):
    if private or request.app.state.shared_access or request.url.path == "/v1/rule-drafts":
        response.headers.update(PRIVATE_HEADERS)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    path = request.url.path
    if path in {"/", "/ui"} or path.startswith("/ui/"):
        response.headers["Content-Security-Policy"] = UI_CONTENT_SECURITY_POLICY
    return response


@app.middleware("http")
async def observe_requests(request, call_next):
    request.state.request_id = request_id(request)
    start = perf_counter()
    status = 500
    try:
        try:
            response = await call_next(request)
        except Exception as error:
            # Raw exception text/tracebacks can contain credentials or request data.
            LOGGER.error("unexpected_error", extra={
                "request_id": request.state.request_id, "status": 500,
                "route": route_label(request), "exception_type": type(error).__name__,
            })
            response = response_headers(
                request, PlainTextResponse("Internal Server Error", status_code=500), private=True,
            )
        status = response.status_code
        response.headers["X-Request-ID"] = request.state.request_id
        return response
    finally:
        log_http(LOGGER, request, status, start)


WEB = Path(__file__).resolve().parents[1] / "web"
app.mount("/ui", StaticFiles(directory=WEB), name="ui")


@app.get("/", include_in_schema=False)
def workspace(_account_id: AccountID):
    return FileResponse(WEB / "index.html")


@app.get("/healthz", include_in_schema=False)
def health():
    try:
        with connect() as db:
            db.execute("SELECT 1")
    except OperationalError:
        raise HTTPException(503, "Database unavailable") from None
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readiness():
    try:
        with connect() as db:
            applied = {row["version"] for row in db.execute("SELECT version FROM qbt_schema_migrations")}
        ready = applied == {version for version, _, _ in MIGRATIONS} and build_id() == BUILD
    except (DatabaseError, OSError):
        ready = False
    if not ready:
        raise HTTPException(503, "Platform is not ready")
    return {"status": "ready"}


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request):
    if request.app.state.shared_access:
        raise HTTPException(404, "Not found")
    try:
        content = generate_latest(REGISTRY)
    except DatabaseError:
        raise HTTPException(503, "Metrics unavailable") from None
    return Response(content, headers={**PRIVATE_HEADERS, "Content-Type": CONTENT_TYPE_LATEST})


def _age_seconds(value):
    return None if value is None else float(value)


def _live_worker_grace_seconds():
    # A worker counts as live while its heartbeat is within 3 x the worker lease,
    # the same grace reconcile() uses to fail stranded builds (worker.Settings.lease,
    # default 30 seconds, from QBT_WORKER_LEASE_SECONDS). An invalid setting falls
    # back to the default: the worker itself refuses to start on one.
    try:
        lease = float(os.environ.get("QBT_WORKER_LEASE_SECONDS", "30"))
        if not math.isfinite(lease) or lease <= 0:
            raise ValueError
    except ValueError:
        lease = 30.0
    return 3 * lease


@app.get("/capacity", include_in_schema=False)
def capacity(request: Request, account_id: AccountID):
    # Private execution-capacity signal: unlike /metrics it also answers in shared mode,
    # so a dead worker fleet cannot hide behind a healthy API probe. In shared mode it
    # is operator-only: only the Local project owner (Basic auth with the owner token)
    # may read it, so it stays private behind a reverse proxy. In local mode the API
    # is single-user on loopback by construction. It carries no project or run
    # identifiers. API startup and submissions never wait on a worker; this endpoint
    # only reads the heartbeat and run tables. It adds no admission gating.
    # Workers count as compatible only while live (seen within the grace above);
    # a dead worker's stale heartbeat must not look like capacity.
    if request.app.state.shared_access:
        with connect() as db:
            owner = db.execute("SELECT 1 FROM qbt_projects WHERE id = %s AND owner_id = %s",
                               (LOCAL_PROJECT_ID, account_id)).fetchone()
        if owner is None:
            raise HTTPException(403, "Local project owner required")
    with connect() as db:
        row = db.execute("""
            WITH workers AS (
                SELECT count(*) AS compatible,
                       EXTRACT(EPOCH FROM (statement_timestamp() - MAX(last_seen))) AS newest_seen_seconds,
                       EXTRACT(EPOCH FROM (statement_timestamp() - MIN(last_seen))) AS oldest_seen_seconds
                FROM qbt_workers
                WHERE build = %s
                  AND last_seen >= statement_timestamp() - %s * interval '1 second'
            ), queue AS (
                SELECT count(*) FILTER (WHERE state = 'queued') AS queued,
                       count(*) FILTER (WHERE state = 'running') AS running,
                       EXTRACT(EPOCH FROM (statement_timestamp() - MIN(created_at) FILTER (WHERE state = 'queued')))
                           AS oldest_queued_seconds
                FROM qbt_runs
            ), synthetic AS (
                SELECT EXTRACT(EPOCH FROM (statement_timestamp() - MAX(finished_at)))
                    AS last_completed_seconds
                FROM qbt_runs
                WHERE origin_kind = 'synthetic' AND state = 'succeeded' AND finished_at IS NOT NULL
            )
            SELECT w.compatible, w.newest_seen_seconds, w.oldest_seen_seconds,
                   q.queued, q.running, q.oldest_queued_seconds, s.last_completed_seconds
            FROM workers w, queue q, synthetic s
        """, (app.state.build, _live_worker_grace_seconds())).fetchone()
    return JSONResponse({
        "build": app.state.build,
        "workers": {
            "compatible": row["compatible"],
            "newest_seen_seconds": _age_seconds(row["newest_seen_seconds"]),
            "oldest_seen_seconds": _age_seconds(row["oldest_seen_seconds"]),
        },
        "queue": {
            "queued": row["queued"],
            "running": row["running"],
            "oldest_queued_seconds": _age_seconds(row["oldest_queued_seconds"]),
        },
        "synthetic": {"last_completed_seconds": _age_seconds(row["last_completed_seconds"])},
    }, headers=PRIVATE_HEADERS)


@app.get("/v1/run-options")
def run_options(request: Request):
    provider = rule_drafts.configured_provider()
    try:
        rule_drafts.route_budget(provider, shared_access=request.app.state.shared_access)
    except ValueError:
        provider = None
    return {**Options.model_json_schema(), "strategy_catalog": STRATEGY_CATALOG,
            "rule_drafting": provider is not None}


@app.post("/v1/datasets", status_code=201)
async def upload(
    request: Request, project_id: ProjectID, symbol: DatasetLabel = None, quote_currency: DatasetLabel = None,
):
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    file_format = DATASET_FORMATS.get(media_type)
    if file_format is None:
        raise HTTPException(415, "Export as CSV (text/csv) or Parquet (application/vnd.apache.parquet).")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "Dataset exceeds 8 MiB")
        content.extend(chunk)
    if not content:
        raise HTTPException(422, "Empty dataset")
    return await run_in_threadpool(store_dataset, project_id, bytes(content), file_format, symbol, quote_currency,
                                   request.app.state.project_quotas, cli_slot=cli_slot)


@app.get("/v1/datasets")
def list_datasets(project_id: ProjectID):
    with connect() as db:
        rows = db.execute(f"SELECT {DATASET_FIELDS} FROM qbt_datasets WHERE project_id = %s ORDER BY id",
                          (project_id,)).fetchall()
    return {"datasets": [dataset_metadata(row) for row in rows]}


@app.post("/v1/rules/validate")
def validate_rule(document: dict[str, Any], _project_id: ProjectID):
    return validate_rule_document(document)


class RuleDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: Annotated[str, Field(strict=True, min_length=1, max_length=2000)]


@app.post("/v1/rule-drafts")
async def make_rule_draft(body: RuleDraftRequest, request: Request, project_id: ProjectID):
    provider = rule_drafts.configured_provider()
    if provider is None:
        raise HTTPException(404, "AI drafting is not configured")
    prompt = body.request.strip()
    if not prompt:
        raise HTTPException(422, "Describe the rule you want to draft")
    try:
        budget = rule_drafts.route_budget(provider, shared_access=request.app.state.shared_access)
    except ValueError:
        raise HTTPException(503, "Rule draft spend quota is not configured") from None
    if budget is not None:
        provider = rule_drafts.BudgetedProvider(provider, project_id, budget)
    elif not request.app.state.rule_draft_limit.take(project_id):
        raise HTTPException(429, "Too many rule drafts; retry in a minute", headers={"Retry-After": "60"})
    try:
        return await rule_drafts.draft(
            provider, prompt, STRATEGY_CATALOG["rule_document"], validate=validate_rule_document,
        )
    except rule_draft_budget.DraftRejected as error:
        if error.reason == "input":
            raise HTTPException(422, "Rule draft exceeds the configured model input limit") from None
        if error.reason == "rate":
            raise HTTPException(429, "Too many rule drafts; retry in a minute",
                                headers={"Retry-After": "60"}) from None
        if error.reason == "overage":
            raise HTTPException(503, "Rule drafting paused after a model usage overage") from None
        raise HTTPException(429, "Daily rule draft spend quota exhausted") from None
    except DatabaseError:
        raise HTTPException(503, "Rule draft spend quota unavailable") from None
    except TimeoutError:
        raise HTTPException(504, "Rule draft provider timed out") from None
    except rule_drafts.ProviderError:
        raise HTTPException(502, "Rule draft provider unavailable") from None


@app.get("/v1/datasets/{dataset_id}")
def get_dataset(dataset_id: DatasetID, project_id: ProjectID):
    with connect() as db:
        row = db.execute(f"SELECT {DATASET_FIELDS} FROM qbt_datasets WHERE project_id = %s AND id = %s",
                         (project_id, dataset_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown dataset")
    return dataset_metadata(row)


BARS_PER_DAY = {"1m": 1440, "5m": 288, "15m": 96, "30m": 48, "1h": 24, "4h": 6, "1d": 1}


def freeze_search(dataset, options):
    if options.get("windows") is not None:
        raise HTTPException(422, "Parameter search cannot be combined with walk-forward")
    if options["strategy"] in (COMPARISON_ID, USER_RULE):
        raise HTTPException(422, "Select a single built-in strategy for parameter search")
    if dataset["validation"] is None:
        raise HTTPException(422, "Validate this dataset before searching")
    limit = app.state.max_search_trials
    search = options["search"]
    cap_error = f"Search exceeds QBT_MAX_SEARCH_TRIALS={limit}"
    if search.get("max_trials", limit) > limit or search["method"].get("random", {}).get("samples", 0) > limit:
        raise HTTPException(422, cap_error)
    spec = {
        **search, "version": 1, "strategy": options["strategy"], "fixed": options["params"],
        "max_trials": search.get("max_trials", limit),
        "config": {
            "initial_capital": options["capital"], "trading_fee": options["fee"],
            "slippage": options["slippage"], "risk_free_rate": options["risk_free"],
            "timeframe": dataset["validation"]["timeframe"],
        },
        "budget": {
            "daily_limit": options["daily_limit"], "min_notional": options["min_notional"],
            "include_fees": options["limit_includes_fees"], "entry_amount": options.get("order_amount"),
        },
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        source = path / ("input." + dataset["format"])
        source.write_bytes(storage.read_content(dataset, "csv"))
        spec_file = path / "spec.json"
        spec_file.write_text(json.dumps(spec))
        try:
            with cli_slot():
                result = subprocess.run(
                    [str(BINARY), "search", "--validate-only", "--input", str(source),
                     "--spec", str(spec_file), "--max-candidates", str(limit)],
                    capture_output=True, timeout=30, env=cli_environment(),
                )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(503, "Search resolution timed out") from exc
        if result.returncode:
            error = result.stderr.decode(errors="replace")
            raise HTTPException(422, cap_error if cap_error in error else error[:2000])
    metadata = dataset_metadata({
        field: dataset.get(field) if field == "source" else dataset[field] for field in DATASET_COLUMNS
    })
    return Jsonb({"version": 1, "build": app.state.build, "dataset": metadata, "search": json.loads(result.stdout)})


def freeze_run(dataset, options):
    if "search" in options:
        return freeze_search(dataset, options)

    rule = options.get("rule")
    if isinstance(rule, dict) and "schema" in rule:
        validation = validate_rule_document(rule)
        if not validation["valid"]:
            raise HTTPException(422, detail=[
                {
                    "loc": ["body", "options", "rule", *rule_error_location(error["path"])],
                    "msg": error["message"],
                    "type": "rule_document",
                }
                for error in validation["errors"]
            ])
    timeframe = (dataset["validation"] or {}).get("timeframe", "1h")
    windows = options.get("windows")
    if windows:
        if options["strategy"] == COMPARISON_ID:
            raise HTTPException(422, "Select one strategy for walk-forward")
        if dataset["validation"] is None:
            raise HTTPException(422, "Validate this dataset before evaluating windows")
        required = (windows["train_months"] + windows["test_months"]) * 30 * BARS_PER_DAY[timeframe]
        if dataset["validation"]["row_count"] < required:
            interval = "hourly" if timeframe == "1h" else timeframe
            raise HTTPException(422, f"Walk-forward requires at least {required} {interval} bars")
    if dataset["validation"] is None:
        if options.get("rule"):
            raise HTTPException(422, "Validate this dataset before submitting a user rule")
        return None
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / ("input." + dataset["format"])
        source.write_bytes(storage.read_content(dataset, "csv"))
        manifest = Path(tmp) / "manifest.json"
        execution = {key: value for key, value in options.items() if key != "windows"}
        flags = option_flags(
            {**execution, "symbol": dataset["symbol"], "quote_currency": dataset["quote_currency"]}, Path(tmp),
        )
        if timeframe != "1h":
            flags.extend(["--timeframe", timeframe])
        try:
            with cli_slot():
                result = subprocess.run([str(BINARY), "run", "--input", str(source), "--manifest-only",
                                         "--save-manifest", str(manifest), *flags], capture_output=True, timeout=30,
                                        env=cli_environment())
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(503, "Run resolution timed out") from exc
        if result.returncode:
            raise HTTPException(422, result.stderr.decode(errors="replace")[:2000])
        saved = manifest.read_text()
        if windows:
            saved = json.dumps({**json.loads(saved), "windows": windows})
        metadata = dataset_metadata({
            field: dataset.get(field) if field == "source" else dataset[field]
            for field in DATASET_COLUMNS
        })
        return Jsonb({"version": 1, "build": app.state.build, "dataset": metadata, "manifest": saved})


def public_snapshot(snapshot):
    if "manifest" not in snapshot:
        return snapshot
    return {**snapshot, "manifest": json.loads(snapshot["manifest"])}


def submission_options(submission):
    options = submission.options.model_dump()
    if options["rule"] is None:
        del options["rule"]
    if submission.windows is not None:
        options["windows"] = submission.windows.model_dump()
    if submission.search is not None:
        options["search"] = submission.search.model_dump(exclude_none=True)
    return options


def submission_dataset(db, project_id, submission):
    if submission.origin_run_id is not None and db.execute(
        "SELECT 1 FROM qbt_runs WHERE project_id = %s AND id = %s",
        (project_id, submission.origin_run_id),
    ).fetchone() is None:
        raise HTTPException(404, "Unknown origin run")

    dataset = db.execute(f"""
        SELECT {DATASET_FIELDS}, csv, {storage.REFERENCE_FIELDS}
        FROM qbt_datasets WHERE project_id = %s AND id = %s
    """, (project_id, submission.dataset)).fetchone()
    if dataset is None:
        raise HTTPException(404, "Unknown dataset")
    return dataset


def replay_existing(db, project_id, key, submission, explicit, options, origin_kind):
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (str(project_id), key))
    existing = db.execute("""
        SELECT id, state, dataset = %s AND (request_options = %s OR options = %s)
               AND origin_run_id IS NOT DISTINCT FROM %s
               AND origin_kind IS NOT DISTINCT FROM %s AS matches
        FROM qbt_runs WHERE project_id = %s AND idempotency_key = %s
    """, (submission.dataset, explicit, Jsonb(options), submission.origin_run_id, origin_kind,
          project_id, key)).fetchone()
    if existing is None:
        return None
    if not existing["matches"]:
        raise HTTPException(409, "Idempotency-Key already used for a different run request")
    return {"id": existing["id"], "state": existing["state"]}


def enforce_active_run_quota(db, project_id, quotas):
    limit = quotas["active_runs"]
    if limit is None:
        return
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
               (str(project_id), "project-quota"))
    active = db.execute("""
        SELECT count(*) AS active_count FROM qbt_runs
        WHERE project_id = %s AND state IN ('queued', 'running')
    """, (project_id,)).fetchone()["active_count"]
    if active >= limit:
        raise HTTPException(429, f"Project active run limit QBT_MAX_ACTIVE_RUNS_PER_PROJECT={limit} exceeded")


@app.post("/v1/runs", status_code=202)
def submit(
    request: Request, submission: Submission, project_id: ProjectID,
    idempotency_key: Annotated[list[str] | None, Header()] = None,
):
    key = None
    if idempotency_key is not None:
        if len(idempotency_key) != 1:
            raise HTTPException(422, "Send exactly one Idempotency-Key header")
        key = idempotency_key[0]
        if not 1 <= len(key) <= 128 or any(not "!" <= char <= "~" or char == "," for char in key):
            raise HTTPException(422, "Idempotency-Key must contain 1–128 visible ASCII characters without commas")

    if submission.synthetic and submission.origin_run_id is not None:
        raise HTTPException(422, "A synthetic run cannot copy another run")
    origin_kind = ("synthetic" if submission.synthetic
                   else "copy" if submission.origin_run_id is not None else None)

    options = submission_options(submission)
    explicit_options = submission.options.model_dump(exclude_unset=True)
    for evaluation in ("windows", "search"):
        if evaluation in options:
            explicit_options[evaluation] = options[evaluation]
    explicit = Jsonb(explicit_options)
    with connect() as db:
        if key is not None:
            replayed = replay_existing(db, project_id, key, submission, explicit, options, origin_kind)
            if replayed is not None:
                request.state.run_id = replayed["id"]
                return replayed

        dataset = submission_dataset(db, project_id, submission)

    snapshot = freeze_run(dataset, options)
    with connect() as db:
        # A concurrent request may have inserted this key while the run was resolved.
        if key is not None:
            replayed = replay_existing(db, project_id, key, submission, explicit, options, origin_kind)
            if replayed is not None:
                request.state.run_id = replayed["id"]
                return replayed
        enforce_active_run_quota(db, project_id, app.state.project_quotas)
        row = db.execute("""
            INSERT INTO qbt_runs (id, project_id, dataset, options, build, idempotency_key,
                                  resolved_spec, request_options, origin_run_id, origin_kind)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, state
        """, (uuid4(), project_id, submission.dataset, Jsonb(options), app.state.build, key, snapshot, explicit,
              submission.origin_run_id, origin_kind)).fetchone()
    request.state.run_id = row["id"]
    return {"id": row["id"], "state": row["state"]}


@app.post("/v1/runs/validate")
def validate_run(submission: Submission, project_id: ProjectID):
    with connect() as db:
        dataset = submission_dataset(db, project_id, submission)
    snapshot = freeze_run(dataset, submission_options(submission))
    return {"valid": True, "resolved_spec": public_snapshot(snapshot.obj) if snapshot is not None else None}


@app.post("/v1/runs/{run_id}/repeat", status_code=202)
def repeat(request: Request, run_id: UUID, project_id: ProjectID):
    with connect() as db:
        source = db.execute("""
            SELECT build, resolved_spec IS NOT NULL AS frozen FROM qbt_runs WHERE project_id = %s AND id = %s
        """, (project_id, run_id)).fetchone()
        if source is None:
            raise HTTPException(404, "Unknown run")
        if not source["frozen"]:
            raise HTTPException(409, "This run has no saved specification")
        if source["build"] != app.state.build:
            raise HTTPException(409, "The original build is unavailable.")
        enforce_active_run_quota(db, project_id, app.state.project_quotas)
        row = db.execute("""
            INSERT INTO qbt_runs (id, project_id, dataset, options, build, resolved_spec, origin_run_id, origin_kind)
            SELECT %s, project_id, dataset, options, build, resolved_spec, id, 'repeat'
            FROM qbt_runs WHERE project_id = %s AND id = %s
            RETURNING id, state
        """, (uuid4(), project_id, run_id)).fetchone()
    request.state.run_id = row["id"]
    return row


@app.get("/v1/runs")
def list_runs(project_id: ProjectID, limit: Annotated[int, Query(ge=1, le=100)] = 20, before: UUID | None = None):
    with connect() as db:
        params = [project_id]
        cursor = ""
        if before is not None:
            anchor = db.execute("SELECT created_at FROM qbt_runs WHERE project_id = %s AND id = %s",
                                (project_id, before)).fetchone()
            if anchor is None:
                raise HTTPException(404, "Unknown history cursor")
            cursor = "AND (created_at, id) < (%s, %s)"
            params.extend((anchor["created_at"], before))
        rows = db.execute(f"""
            SELECT id, created_at, state, COALESCE(options->'rule'->>'name', options->>'strategy') AS strategy,
                   options->'windows' AS windows, options ? 'search' AS search, options->'capital' AS capital,
                   options->'daily_limit' AS daily_limit, origin_run_id, origin_kind, error_class
            FROM qbt_runs WHERE project_id = %s {cursor}
            ORDER BY created_at DESC, id DESC LIMIT %s
        """, (*params, limit + 1)).fetchall()
    return {"runs": rows[:limit], "next": rows[limit - 1]["id"] if len(rows) > limit else None}


@app.get("/v1/runs/{run_id}")
def status(run_id: UUID, project_id: ProjectID, request: Request):
    with connect() as db:
        row = db.execute("""
            SELECT r.id, r.dataset, r.options, r.build, r.state, r.error, r.resolved_spec,
                   r.origin_run_id, r.origin_kind, r.attempts AS attempt, r.error_class, r.run_progress,
                   r.state = 'running' AND r.expires_at <= statement_timestamp() AS lease_expired,
                   EXTRACT(EPOCH FROM (COALESCE(r.first_started_at,
                       CASE WHEN r.attempts = 0
                           THEN COALESCE(r.finished_at, CASE WHEN r.state = 'queued' THEN statement_timestamp() END)
                       END) - r.created_at))::float8 AS queue_seconds,
                   EXTRACT(EPOCH FROM (LEAST(r.finished_at, r.expires_at, statement_timestamp())
                       - r.attempt_started_at))::float8 AS execution_seconds,
                   CASE WHEN r.resolved_spec IS NULL THEN d.symbol
                        ELSE r.resolved_spec #>> '{dataset,symbol}' END AS symbol,
                   CASE WHEN r.resolved_spec IS NULL THEN d.quote_currency
                        ELSE r.resolved_spec #>> '{dataset,quote_currency}' END AS quote_currency
            FROM qbt_runs r JOIN qbt_datasets d ON (d.project_id, d.id) = (r.project_id, r.dataset)
            WHERE r.project_id = %s AND r.id = %s
        """, (project_id, run_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown run")
        links = []
        if row["state"] == "succeeded":
            links = db.execute(
                "SELECT name FROM qbt_artifacts WHERE run_id = %s ORDER BY name", (run_id,),
            ).fetchall()
    if row["resolved_spec"] is not None:
        row["resolved_spec"] = public_snapshot(row["resolved_spec"])
        if row["build"] == app.state.build:
            row["strategy_entry_defaults"] = STRATEGY_ENTRY_DEFAULTS
    snapshot = row.pop("run_progress")
    lease_expired = row.pop("lease_expired")
    state = row["state"]
    if lease_expired:
        snapshot = {"stage": "retrying"}
        row["error_class"] = "lease_expired"
    elif state != "running" or snapshot is None:
        snapshot = {"stage": "published" if state == "succeeded" else state}
    row["progress"] = {"unit": None, "completed": None, "total": None, **snapshot}
    selector = f"?project={project_id}" if request.app.state.shared_access else ""
    row["artifacts"] = {item["name"]: f"/v1/runs/{run_id}/artifacts/{item['name']}{selector}" for item in links}
    return row


@app.post("/v1/runs/{run_id}/cancel")
def cancel(run_id: UUID, project_id: ProjectID):
    with connect() as db:
        row = db.execute("SELECT state FROM qbt_runs WHERE project_id = %s AND id = %s FOR UPDATE",
                         (project_id, run_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown run")
        if row["state"] in ("queued", "running"):
            db.execute("""
                UPDATE qbt_runs SET state = 'cancelled', attempt = NULL, expires_at = NULL,
                    run_progress = NULL, finished_at = LEAST(expires_at, clock_timestamp())
                WHERE project_id = %s AND id = %s
            """, (project_id, run_id))
        elif row["state"] != "cancelled":
            raise HTTPException(409, "Run already finished")
    return {"id": run_id, "state": "cancelled"}


@app.get("/v1/runs/{run_id}/artifacts/{name}")
def download(run_id: UUID, name: str, project_id: ProjectID, link: bool = False):
    if name not in ARTIFACTS:
        raise HTTPException(404, "Unknown artifact")
    with connect() as db:
        row = db.execute(f"""
            SELECT a.content, {storage.REFERENCE_FIELDS}
            FROM qbt_artifacts a JOIN qbt_runs r ON r.id = a.run_id
            WHERE r.project_id = %s AND a.run_id = %s AND a.name = %s AND r.state = 'succeeded'
        """, (project_id, run_id, name)).fetchone()
    if row is None:
        raise HTTPException(404, "Artifact unavailable")
    if link:
        if row["object_key"] is None:
            raise HTTPException(409, "Signed links require a migrated artifact")
        return JSONResponse(
            {"url": storage.require_store().signed_url(row["object_key"]), "expires_in": storage.LINK_SECONDS},
            headers=PRIVATE_HEADERS,
        )
    return Response(
        storage.read_content(row, "content"), media_type=ARTIFACTS[name],
        headers={**PRIVATE_HEADERS, "Content-Disposition": f'attachment; filename="{name}"'},
    )
