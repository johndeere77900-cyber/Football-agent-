-- Phase 2 durable lifecycle schema (PostgreSQL / Neon)
--
-- REPOSITORY-ONLY PROPOSAL. Freebuff must never apply this file or connect to
-- Neon. ChatGPT reviews and executes any authorised production migration.
--
-- All statements are idempotent so a reviewed run can be replayed safely.
--
-- lifecycle_storage.ensure_schema() validates exactly these columns before the
-- application will run against PostgreSQL:
--   prediction_snapshots     -> idempotency_key, lifecycle_id, model_inputs_json
--   live_match_lifecycle     -> prediction_cycle_key
--   live_match_observations, prediction_grading_ledger, model_calibration_versions
-- Every one of them is declared below.

-- 1. Durable match lifecycle ------------------------------------------------
CREATE TABLE IF NOT EXISTS live_match_lifecycle (
    lifecycle_id          TEXT PRIMARY KEY,
    sport                 TEXT NOT NULL,
    canonical_fixture_key TEXT NOT NULL,
    provider              TEXT,
    provider_fixture_id   TEXT,
    league_id             BIGINT,
    season                INTEGER,
    home_team_id          TEXT,
    away_team_id          TEXT,
    kickoff_at            TEXT,
    stage                 TEXT NOT NULL,
    provider_status       TEXT,
    first_discovered_at   TEXT NOT NULL,
    last_processed_at     TEXT,
    retry_count           INTEGER NOT NULL DEFAULT 0,
    next_retry_at         TEXT,
    error_state           TEXT,
    error_class           TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    prediction_cycle_key  TEXT,
    CONSTRAINT uq_lifecycle_sport_fixture UNIQUE (sport, canonical_fixture_key)
);

-- Existing installations predate the cycle key, so add it idempotently.
ALTER TABLE live_match_lifecycle ADD COLUMN IF NOT EXISTS prediction_cycle_key TEXT;

CREATE INDEX IF NOT EXISTS idx_lifecycle_stage ON live_match_lifecycle (sport, stage);
CREATE INDEX IF NOT EXISTS idx_lifecycle_kickoff ON live_match_lifecycle (kickoff_at);

-- 2. Append-only provider observations --------------------------------------
CREATE TABLE IF NOT EXISTS live_match_observations (
    id                   BIGSERIAL PRIMARY KEY,
    lifecycle_id         TEXT NOT NULL,
    provider             TEXT NOT NULL,
    provider_fixture_id  TEXT,
    observation_timestamp TEXT NOT NULL,
    lifecycle_context    TEXT NOT NULL,
    provider_status      TEXT,
    observed_fields_json JSONB,
    payload_json         JSONB,
    parser_version       TEXT,
    provenance_json      JSONB,
    observation_key      TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    CONSTRAINT uq_observation_key UNIQUE (observation_key)
);

CREATE INDEX IF NOT EXISTS idx_observations_lifecycle
    ON live_match_observations (lifecycle_id, observation_timestamp);

-- 3. Snapshot idempotency and lifecycle linkage -----------------------------
ALTER TABLE prediction_snapshots ADD COLUMN IF NOT EXISTS idempotency_key TEXT;
ALTER TABLE prediction_snapshots ADD COLUMN IF NOT EXISTS lifecycle_id TEXT;
ALTER TABLE prediction_snapshots ADD COLUMN IF NOT EXISTS model_inputs_json JSONB;

CREATE UNIQUE INDEX IF NOT EXISTS idx_pred_snapshots_idem
    ON prediction_snapshots (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_pred_snapshots_lifecycle
    ON prediction_snapshots (lifecycle_id);

-- 4. Append-only grading ledger ---------------------------------------------
CREATE TABLE IF NOT EXISTS prediction_grading_ledger (
    id                        BIGSERIAL PRIMARY KEY,
    snapshot_id               BIGINT,
    lifecycle_id              TEXT,
    sport                     TEXT NOT NULL,
    market                    TEXT NOT NULL,
    predicted_output_json     JSONB,
    actual_outcome_json       JSONB,
    settlement_status         TEXT NOT NULL,
    settlement_rules_version  TEXT,
    result_provenance_json    JSONB,
    graded_at                 TEXT NOT NULL,
    grading_key               TEXT NOT NULL,
    CONSTRAINT uq_grading_key UNIQUE (grading_key)
);

CREATE INDEX IF NOT EXISTS idx_grading_snapshot ON prediction_grading_ledger (snapshot_id);

-- 5. Controlled calibration / model versions --------------------------------
CREATE TABLE IF NOT EXISTS model_calibration_versions (
    id                      BIGSERIAL PRIMARY KEY,
    sport                   TEXT NOT NULL,
    competition_scope       TEXT NOT NULL,
    model_version           TEXT,
    calibration_version     TEXT NOT NULL,
    training_cutoff         TEXT,
    training_sample_count   INTEGER,
    evaluation_metrics_json JSONB,
    status                  TEXT NOT NULL,
    promoted_at             TEXT,
    rollback_reference      TEXT,
    dataset_identity        TEXT,
    created_at              TEXT NOT NULL,
    CONSTRAINT uq_calibration_version UNIQUE (sport, competition_scope, calibration_version)
);

CREATE INDEX IF NOT EXISTS idx_calibration_active
    ON model_calibration_versions (sport, competition_scope, status, promoted_at DESC);

-- ---------------------------------------------------------------------------
-- Part 3 observability and provider health (additive, nullable-only)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS lifecycle_events (
    id              BIGSERIAL PRIMARY KEY,
    event_key       TEXT NOT NULL UNIQUE,
    event_type      TEXT NOT NULL,
    sport           TEXT,
    lifecycle_id    TEXT,
    provider        TEXT,
    correlation_id  TEXT,
    stage           TEXT,
    outcome         TEXT,
    detail_json     JSONB,
    error_id        TEXT,
    occurred_at     TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_lifecycle ON lifecycle_events (lifecycle_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_events_type ON lifecycle_events (sport, event_type, occurred_at);

CREATE TABLE IF NOT EXISTS provider_health (
    provider                TEXT PRIMARY KEY,
    state                   TEXT NOT NULL,
    consecutive_failures    INTEGER NOT NULL DEFAULT 0,
    consecutive_successes   INTEGER NOT NULL DEFAULT 0,
    last_success_at         TEXT,
    last_failure_at         TEXT,
    last_failure_category   TEXT,
    last_error              TEXT,
    isolation_until         TEXT,
    updated_at              TEXT NOT NULL
);

-- 8. Provider capability verification audit (append-only) -------------------
-- capability_audit.py writes one row per promotion/closure decision. The
-- application never updates or deletes rows, and it never creates this table in
-- production: without it, decisions still apply in process and the audit event
-- reports persisted=false instead of pretending to have been recorded.
CREATE TABLE IF NOT EXISTS provider_capability_audit (
    event_id                   TEXT PRIMARY KEY,
    recorded_at                TEXT NOT NULL,
    provider                   TEXT NOT NULL,
    context                    TEXT NOT NULL,
    ok                         BOOLEAN NOT NULL,
    verified_fields_json       TEXT NOT NULL,
    verified_capabilities_json TEXT NOT NULL,
    evidence                   TEXT,
    evidence_source            TEXT,
    observed_at                TEXT,
    failure_category           TEXT,
    actor                      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_capability_audit_provider
    ON provider_capability_audit (provider, context, recorded_at);

-- 9. Versioned underlying-model artefacts ------------------------------------
-- model_training.py fits attack/defence (football) and offence/defence
-- (basketball) parameters, freezes the training dataset fingerprint and stores
-- out-of-time metrics. Rows are immutable except for `status`
-- (candidate -> active -> retired) so promotion and rollback are reversible and
-- auditable without rewriting parameters.
CREATE TABLE IF NOT EXISTS model_artifacts (
    version             TEXT PRIMARY KEY,
    sport               TEXT NOT NULL,
    status              TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    training_cutoff     TEXT NOT NULL,
    dataset_fingerprint TEXT NOT NULL,
    params_json         TEXT NOT NULL,
    metrics_json        TEXT NOT NULL,
    parent_version      TEXT,
    feature_version     TEXT,
    notes               TEXT
);

CREATE INDEX IF NOT EXISTS idx_model_artifacts_sport_status
    ON model_artifacts (sport, status);
