-- This schema belongs in a dedicated agents database, never the existing QBT platform database.
CREATE TABLE IF NOT EXISTS agents_session (
    session_id text PRIMARY KEY,
    schema_version integer NOT NULL CHECK (schema_version = 1),
    config jsonb NOT NULL,
    cash numeric NOT NULL CHECK (cash >= 0),
    position numeric NOT NULL CHECK (position >= 0),
    paused boolean NOT NULL DEFAULT false,
    pause_reason text,
    lease_owner text,
    lease_epoch bigint NOT NULL DEFAULT 0,
    lease_until timestamptz,
    CHECK ((lease_owner IS NULL) = (lease_until IS NULL))
);
-- Durable restart-failure brake (#218-B1): how many consecutive abnormal
-- worker exits this session has seen, and whether a worker is currently
-- running. A restart that never exits cleanly leaves worker_active true,
-- so the next start can count it even if the dying process recorded nothing.
ALTER TABLE agents_session
    ADD COLUMN IF NOT EXISTS consecutive_failures integer NOT NULL DEFAULT 0
        CHECK (consecutive_failures >= 0);
ALTER TABLE agents_session
    ADD COLUMN IF NOT EXISTS worker_active boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS agents_order (
    client_id text PRIMARY KEY,
    session_id text NOT NULL REFERENCES agents_session(session_id),
    observation_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    side text NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity numeric NOT NULL CHECK (quantity > 0),
    limit_price numeric NOT NULL CHECK (limit_price > 0),
    filled numeric NOT NULL DEFAULT 0 CHECK (filled >= 0 AND filled <= quantity),
    notional numeric NOT NULL DEFAULT 0 CHECK (notional >= 0),
    state text NOT NULL CHECK (state IN ('queued', 'uncertain', 'open', 'filled', 'canceled', 'rejected')),
    venue_id text,
    reconcile_needed boolean NOT NULL DEFAULT false,
    UNIQUE (session_id, observation_id)
);
-- Old rows remain NULL: absence of a journal record is not proof of no send.
ALTER TABLE agents_order
    ADD COLUMN IF NOT EXISTS dispatch_stage text CHECK (dispatch_stage IN ('prepared', 'authorized'));
-- Legacy/fixture orders without a quote deadline still use the observation age limit.
ALTER TABLE agents_order
    ADD COLUMN IF NOT EXISTS submission_deadline timestamptz CHECK (submission_deadline >= observed_at);
CREATE TABLE IF NOT EXISTS agents_journal (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id text NOT NULL REFERENCES agents_session(session_id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL,
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS agents_order_session ON agents_order(session_id, client_id);
CREATE INDEX IF NOT EXISTS agents_journal_session ON agents_journal(session_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS agents_journal_decision
    ON agents_journal(session_id, (payload->>'observation_id')) WHERE kind IN ('decision', 'queued');
CREATE UNIQUE INDEX IF NOT EXISTS agents_dedicated_paper_account
    ON agents_session((config->>'paper_account_id')) WHERE config ? 'paper_account_id';
CREATE INDEX IF NOT EXISTS agents_journal_paper_order
    ON agents_journal(session_id, (payload->>'client_order_id'), seq DESC)
    WHERE kind IN ('queued', 'dispatch_marked', 'cancel_marked', 'ttl_cancel', 'ttl_cancel_skipped', 'venue_update');
CREATE INDEX IF NOT EXISTS agents_journal_cancel_evidence
    ON agents_journal(session_id, (payload->>'client_order_id'), seq DESC)
    WHERE kind IN ('unsent_canceled','dispatch_unmarked')
        OR (kind='venue_update' AND payload->>'state'='canceled');
CREATE UNIQUE INDEX IF NOT EXISTS agents_journal_dispatch_preparation
    ON agents_journal(session_id, (payload->>'client_order_id')) WHERE kind='dispatch_prepared';
-- Active-order lookups (#277): polling, reservation and reconciliation read
-- only queued, uncertain or open orders and rows still flagged for
-- reconciliation. This partial index keeps those reads independent of how
-- much terminal order history a session accumulates.
CREATE INDEX IF NOT EXISTS agents_order_active ON agents_order(session_id, client_id)
    WHERE state IN ('queued', 'uncertain', 'open') OR reconcile_needed;

-- One immutable settlement per reserved model observation.
CREATE UNIQUE INDEX IF NOT EXISTS agents_journal_model_receipt
    ON agents_journal(session_id, (payload->>'observation_id')) WHERE kind='model_receipt';

-- Bounded, read-only broker observation of recently resolved pre-authorization IDs.
CREATE INDEX IF NOT EXISTS agents_journal_resolved_unsent_window
    ON agents_journal(session_id, recorded_at)
    WHERE kind='dispatch_unmarked' AND payload->>'reason'='never_authorized';
CREATE INDEX IF NOT EXISTS agents_journal_resolved_unsent_watch
    ON agents_journal(session_id, (payload->>'client_order_id'), recorded_at DESC)
    WHERE kind='resolved_unsent_watch';
