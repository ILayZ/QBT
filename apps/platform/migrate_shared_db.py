"""Apply schema changes and explicit grants using the offline shared-mode owner."""

from psycopg import sql

from migrations import apply_migrations
from shared import connect, require_database_role

MANAGED_TABLES = (
    "qbt_accounts", "qbt_artifacts", "qbt_datasets", "qbt_object_namespace", "qbt_project_members",
    "qbt_projects", "qbt_rule_draft_calls", "qbt_runs", "qbt_schema_migrations", "qbt_workers",
)
RUNTIME_ROLES = ("qbt_api", "qbt_worker", "qbt_maintenance")

# No blanket grants or default privileges: a new table must independently
# declare the operations required for each service. Keep the migration ledger
# and object namespace read-only outside the migrator.
GRANTS = """
    GRANT SELECT ON qbt_schema_migrations TO qbt_api, qbt_worker, qbt_maintenance;
    GRANT SELECT ON qbt_object_namespace TO qbt_api, qbt_worker, qbt_maintenance;

    GRANT SELECT ON qbt_accounts, qbt_projects, qbt_project_members,
                    qbt_datasets, qbt_runs, qbt_artifacts, qbt_workers TO qbt_api;
    GRANT INSERT, DELETE ON qbt_project_members TO qbt_api;
    GRANT SELECT ON qbt_rule_draft_calls TO qbt_api;
    GRANT INSERT (id, project_id, reserved_at, reserved_nano_usd, daily_limit_nano_usd)
        ON qbt_rule_draft_calls TO qbt_api;
    GRANT UPDATE (state, estimated_nano_usd, input_tokens, output_tokens, finished_at)
        ON qbt_rule_draft_calls TO qbt_api;
    GRANT INSERT ON qbt_datasets, qbt_runs TO qbt_api;
    GRANT UPDATE (format, symbol, quote_currency, validation, source) ON qbt_datasets TO qbt_api;
    GRANT UPDATE (state, attempt, expires_at, run_progress, finished_at) ON qbt_runs TO qbt_api;

    GRANT SELECT ON qbt_datasets, qbt_runs, qbt_workers TO qbt_worker;
    GRANT UPDATE (state, attempts, attempt, expires_at, run_progress, finished_at,
                  error, error_class, first_started_at, attempt_started_at) ON qbt_runs TO qbt_worker;
    GRANT INSERT ON qbt_artifacts TO qbt_worker;
    GRANT INSERT, UPDATE, DELETE ON qbt_workers TO qbt_worker;

    GRANT SELECT ON qbt_accounts, qbt_projects, qbt_datasets, qbt_runs, qbt_artifacts TO qbt_maintenance;
    GRANT INSERT, UPDATE ON qbt_accounts, qbt_projects TO qbt_maintenance;
    GRANT INSERT, UPDATE ON qbt_datasets TO qbt_maintenance;
    GRANT UPDATE (origin_run_id) ON qbt_runs TO qbt_maintenance;
    GRANT UPDATE (object_key, object_sha256, object_size, content) ON qbt_artifacts TO qbt_maintenance;
    GRANT DELETE ON qbt_runs, qbt_artifacts TO qbt_maintenance;
"""


def reconcile_grants(db):
    roles = sql.SQL(", ").join(map(sql.Identifier, RUNTIME_ROLES))
    columns = db.execute("""
        SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum) AS columns
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
        WHERE n.nspname = 'public' AND c.relname = ANY(%s)
          AND a.attnum > 0 AND NOT a.attisdropped
        GROUP BY c.relname ORDER BY c.relname
    """, (list(MANAGED_TABLES),)).fetchall()
    if {row["relname"] for row in columns} != set(MANAGED_TABLES):
        raise RuntimeError("Cannot reconcile grants: expected QBT tables are missing")
    for row in columns:
        table = sql.Identifier("public", row["relname"])
        names = sql.SQL(", ").join(map(sql.Identifier, row["columns"]))
        db.execute(sql.SQL("REVOKE ALL PRIVILEGES ON TABLE {} FROM {}").format(table, roles))
        # Column ACLs can exist independently of table ACLs.
        db.execute(sql.SQL("REVOKE ALL PRIVILEGES ({}) ON TABLE {} FROM {}").format(names, table, roles))
    db.execute(GRANTS)


def migrate():
    with connect() as db:
        # Keep public as the creation schema for unqualified migration DDL.
        # Leaving pg_catalog implicit searches it first; put pg_temp last.
        db.execute("SET LOCAL search_path = public, pg_temp")
        require_database_role(db, "qbt_migrator")
        apply_migrations(db, reject_newer=True)
        reconcile_grants(db)


if __name__ == "__main__":
    migrate()
