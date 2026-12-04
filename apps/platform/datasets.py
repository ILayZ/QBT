"""Validate and store immutable project datasets."""

import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import nullcontext
from pathlib import Path

from psycopg.types.json import Jsonb

import object_storage as storage
from shared import BINARY, connect

OHLCV_COLUMNS = "timestamp,open,high,low,close,volume"
TIMESTAMP_EXAMPLE = "2024-01-01T00:00:00Z"
DATASET_COLUMNS = ("id", "format", "symbol", "quote_currency", "validation", "source")
DATASET_FIELDS = ", ".join(DATASET_COLUMNS)


class DatasetError(Exception):
    def __init__(self, status, detail, *, headers=None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.headers = headers


def inspect_dataset(content, file_format, *, cli_slot=nullcontext):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"input.{file_format}"
        path.write_bytes(content)
        try:
            command = [str(BINARY), "inspect-dataset", "--input", str(path)]
            settings = dict(capture_output=True, text=True, errors="replace", timeout=30,
                            env={**os.environ, "RUST_BACKTRACE": "0"})
            with cli_slot():
                result = subprocess.run([*command, "--timeframe", "auto"], **settings)
                if result.returncode and result.stderr.startswith((
                    "Error: At least two bars are required", "Error: Unsupported bar gap",
                )):
                    # Preserve single-bar uploads and the original hourly validation diagnostics.
                    result = subprocess.run(command, **settings)
        except subprocess.TimeoutExpired as exc:
            raise DatasetError(503, "Dataset validation timed out") from exc
    if result.returncode:
        diagnostic = result.stderr.removeprefix("Error: ").strip()
        summary = diagnostic.split("\n\nCaused by:", 1)[0]
        if summary.startswith("Missing ") and summary.endswith(" column"):
            diagnostic = f"{summary}. Use these exact lowercase column names: {OHLCV_COLUMNS}."
        elif summary.endswith(": invalid timestamp"):
            timestamp_type = "an ISO 8601 timestamp" if file_format == "csv" else "a datetime column or ISO 8601 text"
            diagnostic = f"{summary}. Use {timestamp_type}, for example {TIMESTAMP_EXAMPLE}."
        elif not diagnostic.startswith(("Bar ", "Price series")) and not summary.endswith("must be numeric"):
            export = "a comma-separated CSV with a header row" if file_format == "csv" else "a Parquet file"
            diagnostic = f"Export the data as {export} with these columns: {OHLCV_COLUMNS}.\n{diagnostic}".strip()
        raise DatasetError(422, diagnostic[:2000])
    return json.loads(result.stdout)


def dataset_metadata(row):
    validation = row.pop("validation")
    return {**row, **(validation or dict.fromkeys(("schema_version", "timeframe", "row_count", "start", "end")))}


def stage_dataset(db, store, project_id, dataset_id, content, file_format):
    with db.transaction():
        key = storage.dataset_key(db, project_id, dataset_id)
        storage.object_session_lock(db, key)
        return storage.stage(db, store, key, content, storage.DATASET_MEDIA_TYPES[file_format])


def store_dataset(
    project_id, content, file_format, symbol, quote_currency, quotas, *, source=None, cli_slot=nullcontext,
):
    dataset_id = hashlib.sha256(content).hexdigest()
    with connect() as db:
        row = db.execute(f"SELECT {DATASET_FIELDS} FROM qbt_datasets WHERE project_id = %s AND id = %s",
                         (project_id, dataset_id)).fetchone()
    if row and row["format"] == file_format and row["validation"] is not None:
        if symbol is None and quote_currency is None and (source is None or row["source"] is not None):
            return dataset_metadata(row)
        validation = row["validation"]
    else:
        validation = inspect_dataset(content, file_format, cli_slot=cli_slot)

    store = storage.configured_store() if row is None else None
    content_size = len(content)
    ref = (None, None, None)
    # Closing the connection releases the key fence after commit or rollback.
    with connect() as db:
        if store is not None:
            ref = stage_dataset(db, store, project_id, dataset_id, content, file_format)
            content = None

        with db.transaction():
            if quotas["datasets"] is not None or quotas["dataset_bytes"] is not None:
                db.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                           (str(project_id), "project-quota"))
                exists = db.execute("SELECT 1 FROM qbt_datasets WHERE project_id = %s AND id = %s",
                                    (project_id, dataset_id)).fetchone()
                if exists is None:
                    stored = db.execute("""
                        SELECT count(*) AS dataset_count,
                               COALESCE(sum(COALESCE(object_size, octet_length(csv))), 0) AS dataset_bytes
                        FROM qbt_datasets WHERE project_id = %s
                    """, (project_id,)).fetchone()
                    dataset_limit = quotas["datasets"]
                    if dataset_limit is not None and stored["dataset_count"] >= dataset_limit:
                        raise DatasetError(
                            409, f"Project dataset count limit QBT_MAX_DATASETS_PER_PROJECT={dataset_limit} exceeded",
                        )
                    byte_limit = quotas["dataset_bytes"]
                    if byte_limit is not None and stored["dataset_bytes"] + content_size > byte_limit:
                        raise DatasetError(
                            413, f"Project dataset bytes limit QBT_MAX_DATASET_BYTES_PER_PROJECT={byte_limit} exceeded",
                        )
            # Backfill metadata even if a concurrent upload recorded the hash.
            # Keep the winning immutable bytes and let collection remove a losing upload.
            row = db.execute(f"""
                INSERT INTO qbt_datasets (project_id, id, csv, format, symbol, quote_currency, validation, source,
                                          {storage.REFERENCE_FIELDS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (project_id, id) DO UPDATE SET
                    format = EXCLUDED.format,
                    symbol = COALESCE(qbt_datasets.symbol, EXCLUDED.symbol),
                    quote_currency = COALESCE(qbt_datasets.quote_currency, EXCLUDED.quote_currency),
                    validation = COALESCE(qbt_datasets.validation, EXCLUDED.validation),
                    source = COALESCE(qbt_datasets.source, EXCLUDED.source)
                WHERE (qbt_datasets.validation IS NULL OR qbt_datasets.format = EXCLUDED.format)
                    AND (qbt_datasets.symbol IS NULL OR EXCLUDED.symbol IS NULL
                         OR qbt_datasets.symbol = EXCLUDED.symbol)
                    AND (qbt_datasets.quote_currency IS NULL OR EXCLUDED.quote_currency IS NULL
                         OR qbt_datasets.quote_currency = EXCLUDED.quote_currency)
                RETURNING {DATASET_FIELDS}
            """, (project_id, dataset_id, content, file_format, symbol, quote_currency, Jsonb(validation),
                  Jsonb(source) if source is not None else None, *ref)).fetchone()
            if row is None:
                raise DatasetError(409, "Conflicting metadata for this dataset")
    return dataset_metadata(row)
