import hashlib
import json
import logging
import math
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from migrations import MIGRATIONS, apply_migrations

BINARY = Path(os.environ.get("QBT_BINARY", "target/release/qbt")).resolve()
LOCAL_PROJECT_ID = UUID("00000000-0000-0000-0000-000000000001")
MAX_DATASET_BYTES = 8 * 1024 * 1024
DATASET_LABEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$"
STANDARD_ARTIFACTS = {
    "report.html": "text/html",
    "orders.csv": "text/csv",
    "summary.json": "application/json",
    "equity.json": "application/json",
    "manifest.json": "application/json",
}
PROJECT_QUOTA_DEFAULTS = {
    "datasets": ("QBT_MAX_DATASETS_PER_PROJECT", 100),
    "dataset_bytes": ("QBT_MAX_DATASET_BYTES_PER_PROJECT", 1024 * 1024 * 1024),
    "active_runs": ("QBT_MAX_ACTIVE_RUNS_PER_PROJECT", 10),
}


LOG_FIELDS = (
    "request_id", "run_id", "project_id", "method", "route", "status", "duration_seconds", "error_class",
    "exception_type", "storage_operation", "storage_failure",
)
_build_fingerprint = None


class JsonLogFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname, "logger": record.name, "msg": record.getMessage(),
        }
        payload.update({key: getattr(record, key) for key in LOG_FIELDS if hasattr(record, key)})
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class TextLogFormatter(logging.Formatter):
    def format(self, record):
        fields = "".join(f" {key}={getattr(record, key)}" for key in LOG_FIELDS if hasattr(record, key))
        return super().format(record) + fields


def configure_logging(logger):
    logger.setLevel(os.environ.get("QBT_LOG_LEVEL", "INFO"))
    formatter = JsonLogFormatter() if os.environ.get("QBT_LOG_FORMAT") == "json" else TextLogFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger.handlers[:] = [handler]
    logger.propagate = False


def access_mode():
    setting = os.environ.get("QBT_SHARED_ACCESS", "0")
    if setting not in {"0", "1"}:
        raise RuntimeError("Set QBT_SHARED_ACCESS to 0 (local) or 1 (shared)")
    with connect() as db:
        row = db.execute("SELECT owner_id FROM qbt_projects WHERE id = %s", (LOCAL_PROJECT_ID,)).fetchone()
    bootstrapped = row["owner_id"] is not None
    if setting == "1" and not bootstrapped:
        raise RuntimeError("Bootstrap the Local project owner before enabling shared access")
    if setting == "0" and bootstrapped:
        raise RuntimeError("The Local project has an owner; set QBT_SHARED_ACCESS=1")
    return setting == "1"


ARTIFACTS = {**STANDARD_ARTIFACTS, "search.json": "application/json"}


def max_search_trials():
    try:
        value = int(os.environ.get("QBT_MAX_SEARCH_TRIALS", "200"))
    except ValueError:
        value = 0
    if not 1 <= value <= 10_000:
        raise ValueError("QBT_MAX_SEARCH_TRIALS must be between 1 and 10000")
    return value


def project_quotas(shared_access):
    quotas = {}
    for name, (variable, default) in PROJECT_QUOTA_DEFAULTS.items():
        value = os.environ.get(variable)
        if value is None:
            quotas[name] = default if shared_access else None
            continue
        try:
            limit = int(value)
        except ValueError as exc:
            raise RuntimeError(f"{variable} must be a non-negative integer") from exc
        if limit < 0:
            raise RuntimeError(f"{variable} must be a non-negative integer")
        quotas[name] = limit
    return quotas


def build_id():
    global _build_fingerprint
    with BINARY.open("rb") as binary:
        stat = os.fstat(binary.fileno())
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = _build_fingerprint
        if cached is not None and cached[0] == identity:
            return cached[1]
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
        # Assign as one tuple so concurrent readiness probes always read a matched pair.
        _build_fingerprint = (identity, digest)
        return digest


# Initialized in the API lifespan or worker main, never at import or before a fork.
_pool = None


@contextmanager
def database_pool(*, default_max, connect_timeout, required_capacity=1):
    global _pool
    if _pool is not None:
        raise RuntimeError("The process database pool is already running")
    try:
        minimum = int(os.environ.get("QBT_DB_POOL_MIN", "1"))
        maximum = int(os.environ.get("QBT_DB_POOL_MAX", str(default_max)))
        timeout = float(os.environ.get("QBT_DB_POOL_WAIT_SECONDS", "2"))
    except ValueError:
        raise ValueError("Invalid database pool configuration") from None
    if not (1 <= minimum <= maximum <= 64 and maximum >= required_capacity):
        raise ValueError(
            f"Require 1 <= QBT_DB_POOL_MIN <= QBT_DB_POOL_MAX <= 64 and QBT_DB_POOL_MAX >= {required_capacity}"
        )
    if not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ValueError("QBT_DB_POOL_WAIT_SECONDS must be in (0, 30]")
    pool = ConnectionPool(
        os.environ["DATABASE_URL"], kwargs={"row_factory": dict_row, "connect_timeout": connect_timeout},
        min_size=minimum, max_size=maximum, timeout=timeout, max_waiting=64,
        check=ConnectionPool.check_connection, open=False,
    )
    try:
        pool.open(wait=True, timeout=max(connect_timeout, timeout))
        _pool = pool
        yield pool
    finally:
        _pool = None
        pool.close()


def connect(*, timeout=None, **kwargs):
    pool = _pool
    if pool is None:
        # Standalone maintenance scripts have no service lifecycle and do not leave background workers behind.
        if timeout is not None and "connect_timeout" not in kwargs:
            # libpq uses whole seconds and treats values below two seconds as two.
            kwargs["connect_timeout"] = max(2, math.ceil(timeout))
        return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)
    if kwargs:
        raise TypeError("Pooled connection options must be set at service startup")
    wait = pool.timeout if timeout is None else min(timeout, pool.timeout)
    return pool.connection(timeout=wait)


def initialize():
    with connect() as db:
        apply_migrations(db)


def require_database_role(db, role):
    row = db.execute("""
        SELECT current_user = %s AND current_user = session_user
               AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
                        OR rolreplication OR rolbypassrls) AS valid
        FROM pg_catalog.pg_roles WHERE rolname = current_user
    """, (role,)).fetchone()
    if not row or not row["valid"]:
        raise RuntimeError(f"Expected PostgreSQL role {role} without cluster privileges")


def require_disabled_bootstrap_login(db):
    row = db.execute("""
        SELECT EXISTS (
            SELECT FROM pg_catalog.pg_roles WHERE rolname = 'qbt' AND rolcanlogin
        ) AS enabled, EXISTS (
            SELECT FROM pg_catalog.pg_stat_activity WHERE usename = 'qbt'
              -- Scoped roles may not see other backends' types. The internal
              -- launcher has no database OID; sessions with an OID must
              -- block regardless of whether their backend type is visible.
              AND (datid IS NOT NULL OR (
                   backend_type IS NOT NULL AND backend_type <> 'logical replication launcher'
              ))
        ) AS active
    """).fetchone()
    if not row or row["enabled"] or row["active"]:
        raise RuntimeError(
            "Shared runtime requires the bootstrap PostgreSQL role qbt to be NOLOGIN "
            "and all old sessions to be closed; changing the initialization password does not update an existing volume"
        )


def initialize_runtime(role):
    mode = os.environ.get("QBT_DB_SCHEMA_MODE", "auto")
    require_nologin = os.environ.get("QBT_REQUIRE_BOOTSTRAP_NOLOGIN", "0") == "1"
    is_service = role in ("qbt_api", "qbt_worker")
    if mode == "auto":
        if require_nologin:
            raise RuntimeError("Shared bootstrap verification requires QBT_DB_SCHEMA_MODE=verify")
        if is_service and os.environ.get("QBT_SHARED_ACCESS") == "1":
            # Legacy single-role installations use auto mode with shared
            # access; they still check bootstrap policy before migrations.
            with connect() as db:
                require_disabled_bootstrap_login(db)
        initialize()
        return
    if mode != "verify":
        raise RuntimeError("Set QBT_DB_SCHEMA_MODE to auto or verify")
    with connect() as db:
        require_database_role(db, role)
        found = db.execute("SELECT to_regclass('public.qbt_schema_migrations') AS ledger").fetchone()
        if found["ledger"] is None:
            raise RuntimeError("Platform schema is missing; run the shared database migrator")
        versions = {row["version"] for row in db.execute("SELECT version FROM public.qbt_schema_migrations")}
        if versions != {version for version, _, _ in MIGRATIONS}:
            raise RuntimeError("Platform schema does not match this build; use the matching migrator or image")
        if require_nologin or is_service:
            require_disabled_bootstrap_login(db)


def option_flags(options, work):
    options = options.copy()
    rule = options.pop("rule", None)
    params = options.pop("params", {})
    if rule is not None:
        path = work / "rule.json"
        path.write_text(json.dumps(rule))
        options["strategy"] = "@" + str(path)
    flags = []
    for name, value in options.items():
        flag = "--" + name.replace("_", "-")
        if isinstance(value, bool):
            if value:
                flags.append(flag)
        elif value is not None:
            flags.extend((flag, str(value)))
    for name, value in params.items():
        flags.extend(("--param", f"{name}={value}"))
    return flags
