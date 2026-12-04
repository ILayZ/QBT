import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from migrations import apply_migrations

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


def connect(**kwargs):
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)


def initialize():
    with connect() as db:
        apply_migrations(db)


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
