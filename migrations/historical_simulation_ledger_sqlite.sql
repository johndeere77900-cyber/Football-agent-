-- Historical simulation ledger (SQLite / local development)
--
-- Mirrors migrations/historical_simulation_ledger_postgres.sql. The local
-- application path creates the same table lazily in
-- historical_simulation_ledger.ensure_schema().

CREATE TABLE IF NOT EXISTS historical_simulation_ledger (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    simulation_run_id       TEXT NOT NULL,
    evaluator_version       TEXT NOT NULL,
    sport                   TEXT NOT NULL,
    competition             TEXT,
    season                  TEXT,
    logical_fixture_key     TEXT NOT NULL,
    source_provenance_json  TEXT,
    kickoff_at              TEXT,
    decision_timestamp      TEXT NOT NULL,
    fold_id                 INTEGER,
    training_cutoff         TEXT,
    model_version           TEXT,
    feature_version         TEXT,
    market                  TEXT NOT NULL,
    selection               TEXT,
    line                    REAL,
    probabilities_json      TEXT,
    actual_outcome_json     TEXT,
    settlement_status       TEXT NOT NULL,
    settlement_policy_version TEXT NOT NULL,
    exclusion_reason        TEXT,
    abstention_reason       TEXT,
    prediction_kind         TEXT NOT NULL DEFAULT 'HISTORICAL_SIMULATION',
    record_key              TEXT NOT NULL UNIQUE,
    created_at              TEXT NOT NULL,
    CHECK (prediction_kind = 'HISTORICAL_SIMULATION')
);

CREATE INDEX IF NOT EXISTS idx_historical_sim_run
    ON historical_simulation_ledger (simulation_run_id, market);
CREATE INDEX IF NOT EXISTS idx_historical_sim_fixture
    ON historical_simulation_ledger (logical_fixture_key);
CREATE INDEX IF NOT EXISTS idx_historical_sim_status
    ON historical_simulation_ledger (settlement_status);
