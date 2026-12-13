-- Historical simulation ledger (PostgreSQL / Neon)
--
-- REPOSITORY-ONLY PROPOSAL. Freebuff must never apply this file or connect to
-- Neon. This table is separate from prediction_grading_ledger by design: a
-- simulated historical decision must never be counted as a live prediction.
--
-- All statements are idempotent so a reviewed run can be replayed safely.

CREATE TABLE IF NOT EXISTS historical_simulation_ledger (
    id                        BIGSERIAL PRIMARY KEY,
    simulation_run_id         TEXT NOT NULL,
    evaluator_version         TEXT NOT NULL,
    sport                     TEXT NOT NULL,
    competition               TEXT,
    season                    TEXT,
    logical_fixture_key       TEXT NOT NULL,
    source_provenance_json    JSONB,
    kickoff_at                TEXT,
    decision_timestamp        TEXT NOT NULL,
    fold_id                   INTEGER,
    training_cutoff           TEXT,
    model_version             TEXT,
    feature_version           TEXT,
    market                    TEXT NOT NULL,
    selection                 TEXT,
    line                      DOUBLE PRECISION,
    probabilities_json        JSONB,
    actual_outcome_json       JSONB,
    settlement_status         TEXT NOT NULL,
    settlement_policy_version TEXT NOT NULL,
    exclusion_reason          TEXT,
    abstention_reason         TEXT,
    prediction_kind           TEXT NOT NULL DEFAULT 'HISTORICAL_SIMULATION',
    record_key                TEXT NOT NULL,
    created_at                TEXT NOT NULL,
    CONSTRAINT uq_historical_sim_record UNIQUE (record_key),
    CONSTRAINT ck_historical_sim_kind CHECK (prediction_kind = 'HISTORICAL_SIMULATION')
);

CREATE INDEX IF NOT EXISTS idx_historical_sim_run
    ON historical_simulation_ledger (simulation_run_id, market);
CREATE INDEX IF NOT EXISTS idx_historical_sim_fixture
    ON historical_simulation_ledger (logical_fixture_key);
CREATE INDEX IF NOT EXISTS idx_historical_sim_sport_decision
    ON historical_simulation_ledger (sport, decision_timestamp);
CREATE INDEX IF NOT EXISTS idx_historical_sim_status
    ON historical_simulation_ledger (settlement_status);
