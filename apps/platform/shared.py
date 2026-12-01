import hashlib
import json
import os
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from migrations import apply_migrations

BINARY = Path(os.environ.get("QBT_BINARY", "target/release/qbt")).resolve()
LOCAL_PROJECT_ID = UUID("00000000-0000-0000-0000-000000000001")
ARTIFACTS = {
    "report.html": "text/html",
    "orders.csv": "text/csv",
    "summary.json": "application/json",
    "equity.json": "application/json",
    "manifest.json": "application/json",
}


def build_id():
    with BINARY.open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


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
