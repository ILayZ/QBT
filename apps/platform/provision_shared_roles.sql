-- Run once as the administrator of an isolated QBT PostgreSQL instance,
-- connected to the dedicated platform database, with API and worker stopped.
-- Passwords are set separately via psql \password (not in this file).
BEGIN;
SET LOCAL search_path = pg_catalog, public;
-- Serialize against QBT schema migration. Ownership changes are transactional.
SELECT pg_advisory_xact_lock(5172601);
CREATE ROLE qbt_migrator LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE qbt_api LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE qbt_worker LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE qbt_maintenance LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

DO $$
BEGIN
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO qbt_migrator, qbt_api, qbt_worker, qbt_maintenance',
                   current_database());
END
$$;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO qbt_api, qbt_worker, qbt_maintenance;
GRANT USAGE, CREATE ON SCHEMA public TO qbt_migrator;

-- Existing installations keep their data and identities; transfer only known
-- QBT tables (and their indexes), not unrelated database objects or ownership.
ALTER TABLE IF EXISTS public.qbt_schema_migrations OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_accounts OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_projects OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_rule_draft_calls OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_project_members OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_datasets OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_runs OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_artifacts OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_object_namespace OWNER TO qbt_migrator;
ALTER TABLE IF EXISTS public.qbt_workers OWNER TO qbt_migrator;
COMMIT;
