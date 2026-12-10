"""Apply schema changes and explicit grants using the offline shared-mode owner."""

from migrations import apply_migrations
from shared import connect, require_database_role

# No blanket grants or default privileges: a new table must independently
# declare the operations required for each service. Keep the migration ledger
# and object namespace read-only outside the migrator.
GRANTS = """
    GRANT SELECT ON qbt_schema_migrations TO qbt_api, qbt_worker, qbt_maintenance;
    GRANT SELECT ON qbt_object_namespace TO qbt_api, qbt_worker, qbt_maintenance;

    GRANT SELECT ON qbt_accounts, qbt_projects, qbt_project_members,
                    qbt_datasets, qbt_runs, qbt_artifacts, qbt_workers TO qbt_api;
    GRANT INSERT, DELETE ON qbt_project_members TO qbt_api;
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


def migrate():
    with connect() as db:
        require_database_role(db, "qbt_migrator")
        db.execute("SET LOCAL search_path = public, pg_catalog")
        apply_migrations(db, reject_newer=True)
        db.execute(GRANTS)


if __name__ == "__main__":
    migrate()
