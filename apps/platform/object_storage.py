"""Immutable S3 objects with PostgreSQL publication and collection fencing."""

import hashlib
import os
from contextlib import contextmanager
from functools import cache
from typing import NamedTuple
from uuid import uuid4

LINK_SECONDS = 60
REFERENCE_FIELDS = "object_key, object_sha256, object_size"
DATASET_MEDIA_TYPES = {"csv": "text/csv", "parquet": "application/vnd.apache.parquet"}


class StorageError(Exception):
    """The configured backend could not complete an operation safely."""

    def __init__(self, message, *, operation="unknown", failure="unknown"):
        super().__init__(message)
        self.operation = operation
        self.failure = failure

    def log_details(self):
        # Log only categories defined here or by trusted SDK exception types, never
        # exception messages, endpoint URLs, request headers, or response bodies.
        return {
            "storage_operation": self.operation,
            "storage_failure": self.failure,
            "exception_type": type(self.__cause__ or self).__name__,
        }


def client_failure(error):
    # S3-compatible endpoints may supply arbitrary error codes and messages.
    # Convert HTTP status to a fixed category instead of logging values verbatim.
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status in (401, 403):
        return "access_denied"
    if status == 404:
        return "not_found"
    if status == 412:
        return "precondition_failed"
    if status == 429:
        return "throttled"
    if isinstance(status, int) and 500 <= status < 600:
        return "service_unavailable"
    return "service_error"


class Reference(NamedTuple):
    key: str
    sha256: str
    size: int


class S3Store:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    @contextmanager
    def _operation(self, operation):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            yield
        except (BotoCoreError, ClientError, OSError) as exc:
            # SDK diagnostics can contain endpoint URLs or credential details.
            failure = client_failure(exc) if isinstance(exc, ClientError) else "transport_or_sdk"
            raise StorageError("Object storage operation failed", operation=operation, failure=failure) from exc

    def put(self, key, content, media_type, attachment=None):
        headers = {"ContentType": media_type, "CacheControl": "private, no-store"}
        if attachment is not None:
            headers["ContentDisposition"] = f'attachment; filename="{attachment}"'
        with self._operation("put"):
            self.client.put_object(Bucket=self.bucket, Key=key, Body=content,
                                   IfNoneMatch="*", **headers)

    def read(self, reference):
        with self._operation("read"):
            result = self.client.get_object(Bucket=self.bucket, Key=reference.key)
            with result["Body"] as body:
                if result["ContentLength"] != reference.size:
                    raise StorageError("Object size verification failed", operation="read", failure="size_mismatch")
                content = body.read(reference.size + 1)
        verify(content, reference)
        return content

    def signed_url(self, key):
        with self._operation("sign"):
            return self.client.generate_presigned_url(
                "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=LINK_SECONDS,
            )

    def older_keys(self, prefix, cutoff):
        with self._operation("list"):
            pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
            for page in pages:
                for item in page.get("Contents", ()):
                    if item["LastModified"] < cutoff:
                        yield item["Key"]

    def delete(self, key):
        with self._operation("delete"):
            self.client.delete_object(Bucket=self.bucket, Key=key)


@cache
def _s3_store(bucket, endpoint):
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        client = boto3.session.Session().client(
            "s3", endpoint_url=endpoint,
            config=Config(
                signature_version="s3v4",
                connect_timeout=3, read_timeout=5,
                retries={"total_max_attempts": 1},
                s3={"addressing_style": "path"} if endpoint else None,
            ),
        )
    except (BotoCoreError, ClientError, OSError, ValueError) as exc:
        raise StorageError(
            "Object storage configuration failed", operation="configure", failure="invalid_configuration",
        ) from exc
    return S3Store(client, bucket)


def configured_store():
    bucket = os.getenv("QBT_OBJECT_BUCKET")
    return _s3_store(bucket, os.getenv("QBT_OBJECT_ENDPOINT")) if bucket else None


def require_store():
    store = configured_store()
    if store is None:
        raise StorageError("Object storage is not configured", operation="configure", failure="not_configured")
    return store


def initialize_storage(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS qbt_object_namespace (
            singleton boolean PRIMARY KEY CHECK (singleton),
            id uuid NOT NULL
        );
        ALTER TABLE qbt_datasets
            ALTER COLUMN csv DROP NOT NULL,
            ADD COLUMN IF NOT EXISTS object_key text,
            ADD COLUMN IF NOT EXISTS object_sha256 text,
            ADD COLUMN IF NOT EXISTS object_size bigint CHECK (
                (object_key IS NULL AND object_sha256 IS NULL AND object_size IS NULL AND csv IS NOT NULL)
                OR (object_key IS NOT NULL AND object_sha256 IS NOT NULL AND object_size IS NOT NULL
                    AND object_sha256 = id AND object_size >= 0 AND csv IS NULL)
            );
        ALTER TABLE qbt_artifacts
            ALTER COLUMN content DROP NOT NULL,
            ADD COLUMN IF NOT EXISTS object_key text,
            ADD COLUMN IF NOT EXISTS object_sha256 text,
            ADD COLUMN IF NOT EXISTS object_size bigint CHECK (
                (object_key IS NULL AND object_sha256 IS NULL AND object_size IS NULL AND content IS NOT NULL)
                OR (object_key IS NOT NULL AND object_sha256 IS NOT NULL AND object_size IS NOT NULL
                    AND object_sha256 ~ '^[0-9a-f]{64}$' AND object_size >= 0 AND content IS NULL)
            );
        CREATE UNIQUE INDEX IF NOT EXISTS qbt_dataset_object_key
            ON qbt_datasets (object_key) WHERE object_key IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS qbt_artifact_object_key
            ON qbt_artifacts (object_key) WHERE object_key IS NOT NULL;
    """)
    db.execute("INSERT INTO qbt_object_namespace VALUES (true, %s) ON CONFLICT DO NOTHING", (uuid4(),))


def namespace(db):
    ident = db.execute("SELECT id FROM qbt_object_namespace WHERE singleton").fetchone()["id"]
    return f"qbt/{ident}/"


def dataset_key(db, project_id, dataset_id):
    return f"{namespace(db)}datasets/{project_id}/{dataset_id}/{uuid4()}"


def artifact_keys(db, project_id, run_id, attempt, names):
    prefix = f"{namespace(db)}artifacts/{project_id}/{run_id}/{attempt}/{uuid4()}"
    return {name: f"{prefix}/{name}" for name in names}


def object_lock_id(key):
    # Bigint key locks are separate from two-int idempotency and quota locks.
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)


def object_session_lock(db, key):
    """Fence the key until the caller closes its dedicated connection."""
    db.execute("SELECT pg_advisory_lock(%s)", (object_lock_id(key),))


def object_lock(db, key, *, try_lock=False):
    lock_id = object_lock_id(key)
    if try_lock:
        return db.execute("SELECT pg_try_advisory_xact_lock(%s) AS locked", (lock_id,)).fetchone()["locked"]
    db.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))


def verify(content, reference):
    if len(content) != reference.size or hashlib.sha256(content).hexdigest() != reference.sha256:
        raise StorageError("Object checksum verification failed", operation="read", failure="checksum_mismatch")


def stage(db, store, key, content, media_type, *, attachment=None):
    """Stage and verify bytes under a transaction-scoped key lock."""
    if db.autocommit:
        raise RuntimeError("Object upload requires a publication transaction")
    object_lock(db, key)
    reference = Reference(key, hashlib.sha256(content).hexdigest(), len(content))
    store.put(key, content, media_type, attachment)
    store.read(reference)
    return reference


def read_content(row, legacy_column):
    if row.get("object_key") is None:
        return row[legacy_column]
    reference = Reference(row["object_key"], row["object_sha256"], row["object_size"])
    return require_store().read(reference)
