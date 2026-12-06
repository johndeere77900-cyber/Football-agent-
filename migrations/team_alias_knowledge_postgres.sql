-- Durable canonical team alias knowledge (PostgreSQL / Neon)
--
-- REPOSITORY-ONLY MIGRATION. The application never executes PostgreSQL DDL and
-- never creates this table itself: `team_alias_knowledge.schema_status()`
-- detects it and reports `pending_migration` until it exists. Every statement
-- is idempotent, additive and nullable-only. Nothing here updates, deletes or
-- reassigns an existing `team_identities` row.
--
-- Why a separate table: `team_identities` is keyed by
-- (sport, provider, provider_team_id), so it cannot hold a name-only alias such
-- as 'psg', 'ath madrid' or a provider abbreviation without inventing a fake
-- provider id. This table records those aliases with the competition scope,
-- source and verification status a reviewer needs to audit them.

CREATE TABLE IF NOT EXISTS team_aliases (
    id                  BIGSERIAL PRIMARY KEY,
    sport               TEXT NOT NULL,
    competition_scope   TEXT NOT NULL DEFAULT 'all',
    canonical_id        TEXT NOT NULL,
    provider            TEXT NOT NULL DEFAULT '',
    provider_team_id    TEXT NOT NULL DEFAULT '',
    normalized_alias    TEXT NOT NULL,
    display_name        TEXT,
    alias_source        TEXT NOT NULL,
    verification_status TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    CONSTRAINT uq_team_alias UNIQUE (
        sport, competition_scope, provider, provider_team_id, normalized_alias
    )
);

CREATE INDEX IF NOT EXISTS idx_team_aliases_lookup
    ON team_aliases (sport, normalized_alias, competition_scope);

CREATE INDEX IF NOT EXISTS idx_team_aliases_canonical
    ON team_aliases (sport, canonical_id);
