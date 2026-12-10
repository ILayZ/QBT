"""Migrate historical PostgreSQL bytes and collect abandoned S3 objects."""

import argparse
import hashlib
import re
from datetime import timedelta

from object_storage import (
    DATASET_MEDIA_TYPES,
    StorageError,
    artifact_keys,
    dataset_key,
    namespace,
    object_lock,
    require_store,
    stage,
)
from shared import ARTIFACTS, connect, initialize_runtime

UUID_KEY = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
DATASET_KEY = rf"datasets/{UUID_KEY}/[0-9a-f]{{64}}/{UUID_KEY}"
ARTIFACT_NAMES = "|".join(map(re.escape, ARTIFACTS))
ARTIFACT_KEY = rf"artifacts/{UUID_KEY}/{UUID_KEY}/(?:{UUID_KEY}|historical)/{UUID_KEY}/(?:{ARTIFACT_NAMES})"
MANAGED_KEY = re.compile(rf"(?:{DATASET_KEY}|{ARTIFACT_KEY})")


def migrate_dataset(store):
    with connect() as db, db.transaction():
        row = db.execute("""
            SELECT project_id, id, format, csv FROM qbt_datasets
            WHERE object_key IS NULL
            ORDER BY project_id, id LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if row is None:
            return False
        if hashlib.sha256(row["csv"]).hexdigest() != row["id"]:
            raise StorageError(f"Historical dataset failed checksum verification: {row['id']}")
        key = dataset_key(db, row["project_id"], row["id"])
        ref = stage(db, store, key, row["csv"], DATASET_MEDIA_TYPES[row["format"]])
        db.execute("""
            UPDATE qbt_datasets SET object_key = %s, object_sha256 = %s, object_size = %s, csv = NULL
            WHERE project_id = %s AND id = %s
        """, (*ref, row["project_id"], row["id"]))
    return True


def migrate_artifact(store):
    with connect() as db, db.transaction():
        row = db.execute("""
            SELECT r.project_id, a.run_id, a.name, a.content
            FROM qbt_artifacts a JOIN qbt_runs r ON r.id = a.run_id
            WHERE a.object_key IS NULL AND r.state = 'succeeded' AND a.name = ANY(%s)
            ORDER BY a.run_id, a.name LIMIT 1 FOR UPDATE OF a SKIP LOCKED
        """, (list(ARTIFACTS),)).fetchone()
        if row is None:
            return False
        name = row["name"]
        key = artifact_keys(db, row["project_id"], row["run_id"], "historical", (name,))[name]
        ref = stage(db, store, key, row["content"], ARTIFACTS[name], attachment=name)
        db.execute("""
            UPDATE qbt_artifacts SET object_key = %s, object_sha256 = %s, object_size = %s, content = NULL
            WHERE run_id = %s AND name = %s
        """, (*ref, row["run_id"], name))
    return True


def migrate(store, limit):
    # Each committed row is its own checkpoint. A restart sees only rows that
    # still need migration, including whichever upload/transaction failed.
    datasets = 0
    artifacts = 0
    while datasets < limit and migrate_dataset(store):
        datasets += 1
    while datasets + artifacts < limit and migrate_artifact(store):
        artifacts += 1
    return datasets, artifacts


def collect(store, grace):
    with connect() as db:
        prefix = namespace(db)
        cutoff = db.execute("SELECT clock_timestamp() AS now").fetchone()["now"] - grace

    removed = 0
    for key in store.older_keys(prefix, cutoff):
        if not key.startswith(prefix) or not MANAGED_KEY.fullmatch(key[len(prefix):]):
            continue
        with connect() as db:
            # The reference check must see commits that won the lock before us.
            db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            if not object_lock(db, key, try_lock=True):
                continue
            live = db.execute("""
                SELECT EXISTS (SELECT 1 FROM qbt_datasets WHERE object_key = %s)
                    OR EXISTS (SELECT 1 FROM qbt_artifacts WHERE object_key = %s) AS live
            """, (key, key)).fetchone()["live"]
            if not live:
                store.delete(key)
                removed += 1
    return removed


def positive_int(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("Provide a positive integer")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    migration = commands.add_parser("migrate", help="Convert historical rows in committed batches")
    migration.add_argument("--limit", type=positive_int, default=100, help="Maximum rows to migrate")
    cleanup = commands.add_parser("collect", help="Delete unreferenced objects past the grace period")
    cleanup.add_argument("--grace-hours", type=positive_int, default=24)
    args = parser.parse_args()
    try:
        store = require_store()
        initialize_runtime("qbt_maintenance")
        if args.command == "migrate":
            datasets, artifacts = migrate(store, args.limit)
            print(f"Migrated {datasets} datasets and {artifacts} artifacts")
        else:
            print(f"Removed {collect(store, timedelta(hours=args.grace_hours))} abandoned objects")
    except StorageError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
