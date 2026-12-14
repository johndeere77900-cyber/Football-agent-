CREATE TABLE IF NOT EXISTS model_artifact_activations (
    activation_id        TEXT PRIMARY KEY,
    version              TEXT NOT NULL,
    sport                TEXT NOT NULL,
    activated_at         TEXT NOT NULL,
    deactivated_at       TEXT,
    reason               TEXT,
    actor                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_model_activations_sport_version
    ON model_artifact_activations (sport, version, activated_at);
