"""Permanently delete old finished runs and their artifact references."""

import argparse
from uuid import UUID

from shared import connect, initialize_runtime

BATCH_SIZE = 500

ELIGIBLE_CTE = """
    WITH RECURSIVE eligible AS MATERIALIZED (
        SELECT id, project_id, origin_run_id, finished_at
        FROM qbt_runs
        WHERE state IN ('succeeded', 'failed', 'cancelled')
            AND finished_at < clock_timestamp() - %s * interval '1 day'
            AND (%s::uuid IS NULL OR project_id = %s)
    ), protected(id) AS (
        SELECT r.origin_run_id
        FROM qbt_runs r
        WHERE r.origin_run_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM eligible e WHERE e.id = r.id)
        UNION
        SELECT r.origin_run_id
        FROM qbt_runs r JOIN protected p ON p.id = r.id
        WHERE r.origin_run_id IS NOT NULL
    ), candidates AS MATERIALIZED (
        SELECT e.id, e.project_id, e.finished_at
        FROM eligible e
        WHERE NOT EXISTS (SELECT 1 FROM protected p WHERE p.id = e.id)
    )
"""


def retain(older_than_days, project=None, dry_run=False):
    initialize_runtime("qbt_maintenance")
    counts = {}
    if dry_run:
        with connect() as db:
            rows = db.execute(ELIGIBLE_CTE + """
                SELECT project_id, count(*) AS count
                FROM candidates GROUP BY project_id ORDER BY project_id
            """, (older_than_days, project, project)).fetchall()
            db.rollback()
        return {row["project_id"]: row["count"] for row in rows}

    while True:
        with connect() as db, db.transaction():
            batch = db.execute(ELIGIBLE_CTE + """
                SELECT r.id, r.project_id
                FROM qbt_runs r JOIN candidates c ON c.id = r.id
                ORDER BY c.finished_at, r.id
                LIMIT %s FOR UPDATE OF r SKIP LOCKED
            """, (older_than_days, project, project, BATCH_SIZE)).fetchall()
            if not batch:
                break
            run_ids = [row["id"] for row in batch]
            db.execute(ELIGIBLE_CTE + """
                UPDATE qbt_runs ref SET origin_run_id = NULL
                WHERE ref.origin_run_id = ANY(%s)
                    AND EXISTS (SELECT 1 FROM candidates c WHERE c.id = ref.id)
            """, (older_than_days, project, project, run_ids))
            db.execute("DELETE FROM qbt_artifacts WHERE run_id = ANY(%s)", (run_ids,))
            deleted = db.execute("DELETE FROM qbt_runs WHERE id = ANY(%s) RETURNING project_id", (run_ids,))
            for row in deleted:
                counts[row["project_id"]] = counts.get(row["project_id"], 0) + 1
    return counts


def positive_int(value):
    try:
        result = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Provide an integer of at least 1") from None
    if result < 1:
        raise argparse.ArgumentTypeError("Provide an integer of at least 1")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=positive_int, required=True)
    parser.add_argument("--project", type=UUID)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    counts = retain(args.older_than_days, args.project, args.dry_run)
    if not counts:
        print("No runs eligible for retention")
        return
    verb = "Would delete" if args.dry_run else "Deleted"
    for project_id, count in sorted(counts.items()):
        print(f"{verb} {count} runs for project {project_id}")


if __name__ == "__main__":
    main()
