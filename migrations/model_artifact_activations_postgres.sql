-- 10. Historical activation intervals for model artefacts ---------------------
-- model_artifacts stores only the current status of an artefact, so a replay
-- cannot tell whether a retired row was genuinely active at a past decision
-- timestamp. Every promotion inserts one interval here and retires the open
-- interval of the incumbent. activated_at is never rewritten; only
-- deactivated_at is set, so replacement and rollback keep the history.
-- Existing artefacts have no interval: their historical activation is unknown,
-- and a point-in-time replay refuses them instead of inferring a date.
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
