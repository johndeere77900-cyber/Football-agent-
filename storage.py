"""
Persistent storage for predictions, results, football Elo ratings, Telegram memory,
and API request/cache state.

Supports PostgreSQL (Neon) via `psycopg` when `NEON_DATABASE_URL` is set,
with a local SQLite fallback when absent.

Integrity rules:
- Production environments MUST fail if NEON_DATABASE_URL is missing.
- A prediction is immutable after its first successful save.
- Unique fixture/game ID enforcement.
- Results are idempotent.
- A conflicting second result is rejected with a ValueError.
- Football result grading and Elo updates occur in one transaction.
- Database/schema initialization is safe for existing databases.
- Bounded Telegram memory (max 50 messages per chat).
- Persistent API response caching and atomic request-budget tracking.
"""

import json
import math
import os
import sqlite3
from datetime import datetime, timezone

import config
import elo
import secret_redaction

try:
    import psycopg
except ImportError:
    psycopg = None


# ----------------------------------------------------------------------
# Database helpers & Connection
# ----------------------------------------------------------------------


def is_neon():
    """Return True if Neon PostgreSQL configuration is active."""
    url = getattr(config, "NEON_DATABASE_URL", None) or os.environ.get("NEON_DATABASE_URL")
    return bool(url and url.strip())


def _check_production_env():
    """Raise RuntimeError if running in production without Neon database URL."""
    env = (getattr(config, "ENVIRONMENT", "") or os.environ.get("ENVIRONMENT", "")).lower()
    require_neon = getattr(config, "REQUIRE_NEON", False) or os.environ.get("REQUIRE_NEON", "").lower() in ("true", "1", "yes")

    if (env == "production" or require_neon) and not is_neon():
        raise RuntimeError(
            "NEON_DATABASE_URL is required in production environment. "
            "Silent SQLite fallback is disabled for production workflows."
        )


def _connect():
    """
    Open database connection.

    Uses PostgreSQL (Neon) via psycopg if configured, otherwise SQLite.
    Fails immediately in production if NEON_DATABASE_URL is missing.
    """
    _check_production_env()

    if is_neon():
        if psycopg is None:
            raise RuntimeError("psycopg library is required for Neon PostgreSQL storage.")
        url = getattr(config, "NEON_DATABASE_URL", None) or os.environ.get("NEON_DATABASE_URL")
        try:
            conn = psycopg.connect(url)
        except Exception as exc:
            # A connection failure message must never echo the DSN. The original
            # exception is suppressed so no chained traceback can print it.
            raise RuntimeError(
                "PostgreSQL connection failed: "
                f"{secret_redaction.redact_secrets(exc, limit=500)}"
            ) from None
        return conn, "postgres"
    else:
        conn = sqlite3.connect(config.DB_PATH)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn, "sqlite"


def _utc_now():
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def _validate_positive_int(value, name):
    """Validate a strictly positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_non_negative_int(value, name):
    """Validate a non-negative integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _validate_optional_positive_int(value, name):
    """Validate an optional positive integer."""
    if value is None:
        return None
    return _validate_positive_int(value, name)


def _validate_probability(value, name="probability"):
    """Validate a finite probability in the inclusive range [0, 1]."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number between 0 and 1.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number between 0 and 1.") from exc

    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ValueError(f"{name} must be a number between 0 and 1.")
    return number


def _validate_optional_probability(value, name="probability"):
    """Validate an optional probability in [0, 1] or return None."""
    if value is None:
        return None
    return _validate_probability(value, name)


def _validate_text(value, name, allow_empty=False):
    """Validate a text field."""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string.")
    if not allow_empty and not value.strip():
        raise ValueError(f"{name} cannot be empty.")
    return value


def _json_dumps(value, name):
    """Serialize a JSON value."""
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must contain JSON-serializable data.") from exc


def _json_loads(value):
    """Safely parse JSON or return original dict if already parsed."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return None
    return None


def _ensure_column_sqlite(conn, table, column, coltype):
    """Add a missing column to an existing SQLite table."""
    existing = {
        row[1]
        for row in conn.execute(f"PRAGMA table_info({table})")
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def _normalise_result_pick(value):
    """Normalize a stored prediction label to the canonical result key."""
    if not isinstance(value, str):
        return value

    normalized = value.strip().lower()
    aliases = {
        "home_win": "home_win",
        "home win": "home_win",
        "home": "home_win",
        "h": "home_win",
        "draw": "draw",
        "tie": "draw",
        "x": "draw",
        "away_win": "away_win",
        "away win": "away_win",
        "away": "away_win",
        "a": "away_win",
    }
    return aliases.get(
        normalized,
        normalized.replace("-", "_").replace(" ", "_"),
    )


# ----------------------------------------------------------------------
# Initialization
# ----------------------------------------------------------------------


def init_db():
    """
    Initialize prediction, Elo, bot memory, and API cache storage.

    Safe to call repeatedly.
    """
    conn, db_type = _connect()

    # Resolve canonical team identities before persisting
    import team_identity

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS predictions (
                        id SERIAL PRIMARY KEY,
                        fixture_id BIGINT UNIQUE,
                        match_date TEXT,
                        home_team TEXT,
                        away_team TEXT,
                        league TEXT,
                        markets_json JSONB,
                        confidence_label TEXT,
                        top_pick TEXT,
                        top_probability DOUBLE PRECISION,
                        odds_comparison_json JSONB,
                        actual_home_goals INTEGER,
                        actual_away_goals INTEGER,
                        top_pick_correct INTEGER,
                        home_team_id BIGINT,
                        away_team_id BIGINT,
                        prediction_context TEXT DEFAULT 'PRE_MATCH',
                        model_version TEXT,
                        feature_version TEXT,
                        calibration_version TEXT,
                        quality_gate TEXT,
                        reason_codes_json JSONB,
                        edge DOUBLE PRECISION,
                        ev DOUBLE PRECISION,
                        uncertainty_state TEXT,
                        created_at TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS prediction_snapshots (
                        id BIGSERIAL PRIMARY KEY,
                        fixture_id BIGINT NOT NULL,
                        prediction_timestamp TEXT NOT NULL,
                        kickoff_at TEXT,
                        sport TEXT NOT NULL DEFAULT 'football',
                        league_id BIGINT,
                        season INTEGER,
                        canonical_home_id TEXT,
                        canonical_away_id TEXT,
                        home_team TEXT,
                        away_team TEXT,
                        prediction_context TEXT NOT NULL DEFAULT 'PRE_MATCH',
                        model_version TEXT,
                        feature_version TEXT,
                        calibration_version TEXT,
                        data_cutoff_timestamp TEXT,
                        markets_json JSONB NOT NULL,
                        features_json JSONB,
                        confidence_json JSONB,
                        quality_gate TEXT,
                        reason_codes_json JSONB,
                        odds_comparison_json JSONB,
                        edge DOUBLE PRECISION,
                        ev DOUBLE PRECISION,
                        uncertainty_state TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_fid_ts ON prediction_snapshots (fixture_id, prediction_timestamp)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_lg_kickoff ON prediction_snapshots (league_id, kickoff_at)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_sp_kickoff ON prediction_snapshots (sport, kickoff_at)"
                )
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS model_version TEXT")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS feature_version TEXT")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS calibration_version TEXT")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS quality_gate TEXT")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS reason_codes_json JSONB")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS edge DOUBLE PRECISION")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS ev DOUBLE PRECISION")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS uncertainty_state TEXT")
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS elo_ratings (
                        team_id BIGINT PRIMARY KEY,
                        team_name TEXT,
                        rating DOUBLE PRECISION,
                        updated_at TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS basketball_predictions (
                        id SERIAL PRIMARY KEY,
                        game_id BIGINT UNIQUE,
                        game_date TEXT,
                        home_team TEXT,
                        away_team TEXT,
                        league TEXT,
                        markets_json JSONB,
                        confidence_label TEXT,
                        top_pick TEXT,
                        top_probability DOUBLE PRECISION,
                        actual_home_points INTEGER,
                        actual_away_points INTEGER,
                        top_pick_correct INTEGER,
                        prediction_context TEXT DEFAULT 'PRE_MATCH',
                        model_version TEXT,
                        feature_version TEXT,
                        calibration_version TEXT,
                        quality_gate TEXT,
                        reason_codes_json JSONB,
                        edge DOUBLE PRECISION,
                        ev DOUBLE PRECISION,
                        uncertainty_state TEXT,
                        created_at TEXT
                    )
                    """
                )
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS model_version TEXT")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS feature_version TEXT")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS calibration_version TEXT")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS quality_gate TEXT")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS reason_codes_json JSONB")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS edge DOUBLE PRECISION")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS ev DOUBLE PRECISION")
                cur.execute("ALTER TABLE basketball_predictions ADD COLUMN IF NOT EXISTS uncertainty_state TEXT")
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bot_memory (
                        id SERIAL PRIMARY KEY,
                        chat_id TEXT,
                        role TEXT,
                        text TEXT,
                        timestamp TEXT,
                        created_at TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS api_cache (
                        cache_key TEXT PRIMARY KEY,
                        endpoint TEXT,
                        request_params JSONB,
                        response_payload JSONB,
                        fetched_at TEXT,
                        expires_at TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS quota_ledger_status (
                        id INTEGER PRIMARY KEY,
                        is_corrupted INTEGER NOT NULL DEFAULT 0,
                        corrupted_at TEXT,
                        reason TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO quota_ledger_status (id, is_corrupted)
                    VALUES (1, 0)
                    ON CONFLICT (id) DO NOTHING
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS api_request_counts (
                        id SERIAL PRIMARY KEY,
                        provider TEXT,
                        request_timestamp TEXT,
                        request_date TEXT,
                        endpoint TEXT,
                        request_type TEXT DEFAULT 'historical'
                    )
                    """
                )
                cur.execute(
                    "ALTER TABLE api_request_counts ADD COLUMN IF NOT EXISTS request_type TEXT DEFAULT 'historical'"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS historical_fixtures (
                        fixture_id BIGINT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'api_football',
                        league_id BIGINT NOT NULL,
                        season INTEGER NOT NULL,
                        kickoff_at TEXT NOT NULL,
                        status_short TEXT,
                        home_team_id BIGINT,
                        away_team_id BIGINT,
                        canonical_home_id TEXT,
                        canonical_away_id TEXT,
                        home_team TEXT,
                        away_team TEXT,
                        home_goals INTEGER,
                        away_goals INTEGER,
                        raw_json JSONB NOT NULL,
                        fetched_at TEXT NOT NULL,
                        PRIMARY KEY (source, fixture_id)
                    )
                    """
                )
                cur.execute("ALTER TABLE historical_fixtures ADD COLUMN IF NOT EXISTS canonical_home_id TEXT")
                cur.execute("ALTER TABLE historical_fixtures ADD COLUMN IF NOT EXISTS canonical_away_id TEXT")
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = 'historical_fixtures_pkey'
                        ) AND NOT EXISTS (
                            SELECT 1 FROM pg_constraint c
                            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                            WHERE c.conname = 'historical_fixtures_pkey' AND a.attname = 'source'
                        ) THEN
                            ALTER TABLE historical_fixtures DROP CONSTRAINT historical_fixtures_pkey;
                            ALTER TABLE historical_fixtures ADD PRIMARY KEY (source, fixture_id);
                        END IF;
                    END $$;
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS team_identities (
                        id SERIAL PRIMARY KEY,
                        sport TEXT NOT NULL DEFAULT 'football',
                        canonical_id TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        provider_team_id TEXT NOT NULL,
                        normalized_name TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        league_id BIGINT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        CONSTRAINT idx_team_identities_provider_unique UNIQUE (sport, provider, provider_team_id)
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_team_identities_canonical ON team_identities (sport, canonical_id)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_team_identities_norm_name ON team_identities (sport, normalized_name, league_id)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hist_fixtures_league_season ON historical_fixtures (league_id, season)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hist_fixtures_league_season_kickoff ON historical_fixtures (league_id, season, kickoff_at)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS historical_fixture_enrichment (
                        fixture_id BIGINT NOT NULL,
                        raw_json JSONB NOT NULL,
                        fetched_at TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'api_football',
                        home_shots DOUBLE PRECISION,
                        away_shots DOUBLE PRECISION,
                        home_shots_on_target DOUBLE PRECISION,
                        away_shots_on_target DOUBLE PRECISION,
                        home_corners DOUBLE PRECISION,
                        away_corners DOUBLE PRECISION,
                        home_yellow_cards DOUBLE PRECISION,
                        away_yellow_cards DOUBLE PRECISION,
                        home_red_cards DOUBLE PRECISION,
                        away_red_cards DOUBLE PRECISION,
                        home_possession DOUBLE PRECISION,
                        away_possession DOUBLE PRECISION,
                        home_xg DOUBLE PRECISION,
                        away_xg DOUBLE PRECISION,
                        field_mask TEXT,
                        provider_version TEXT,
                        PRIMARY KEY (source, fixture_id)
                    )
                    """
                )
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = 'historical_fixture_enrichment_pkey'
                        ) AND NOT EXISTS (
                            SELECT 1 FROM pg_constraint c
                            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                            WHERE c.conname = 'historical_fixture_enrichment_pkey' AND a.attname = 'source'
                        ) THEN
                            ALTER TABLE historical_fixture_enrichment DROP CONSTRAINT historical_fixture_enrichment_pkey;
                            ALTER TABLE historical_fixture_enrichment ADD PRIMARY KEY (source, fixture_id);
                        END IF;
                    END $$;
                    """
                )
                for column_name, column_type in (
                    ("home_shots", "DOUBLE PRECISION"),
                    ("away_shots", "DOUBLE PRECISION"),
                    ("home_shots_on_target", "DOUBLE PRECISION"),
                    ("away_shots_on_target", "DOUBLE PRECISION"),
                    ("home_corners", "DOUBLE PRECISION"),
                    ("away_corners", "DOUBLE PRECISION"),
                    ("home_yellow_cards", "DOUBLE PRECISION"),
                    ("away_yellow_cards", "DOUBLE PRECISION"),
                    ("home_red_cards", "DOUBLE PRECISION"),
                    ("away_red_cards", "DOUBLE PRECISION"),
                    ("home_possession", "DOUBLE PRECISION"),
                    ("away_possession", "DOUBLE PRECISION"),
                    ("home_xg", "DOUBLE PRECISION"),
                    ("away_xg", "DOUBLE PRECISION"),
                    ("field_mask", "TEXT"),
                    ("provider_version", "TEXT"),
                ):
                    cur.execute(
                        f"ALTER TABLE historical_fixture_enrichment ADD COLUMN IF NOT EXISTS {column_name} {column_type}"
                    )

                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF (
                            SELECT data_type FROM information_schema.columns
                            WHERE table_name = 'historical_fixture_enrichment'
                              AND column_name = 'field_mask'
                        ) = 'jsonb' THEN
                            EXECUTE 'ALTER TABLE historical_fixture_enrichment '
                                    'ALTER COLUMN field_mask TYPE TEXT USING field_mask::text';
                        END IF;
                    END $$;
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS historical_datasets (
                        sport TEXT NOT NULL DEFAULT 'football',
                        league_id BIGINT NOT NULL,
                        season INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'INCOMPLETE',
                        fixture_count INTEGER NOT NULL DEFAULT 0,
                        expected_pages INTEGER NOT NULL DEFAULT 0,
                        pages_completed INTEGER NOT NULL DEFAULT 0,
                        acquisition_complete INTEGER NOT NULL DEFAULT 0,
                        enrichment_status TEXT NOT NULL DEFAULT 'NONE',
                        rejected_count INTEGER NOT NULL DEFAULT 0,
                        empty_pages_count INTEGER NOT NULL DEFAULT 0,
                        completed_at TEXT,
                        updated_at TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'api_football',
                        error_reason TEXT,
                        PRIMARY KEY (sport, league_id, season)
                    )
                    """
                )
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS sport TEXT NOT NULL DEFAULT 'football'")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS expected_pages INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS pages_completed INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS acquisition_complete INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS enrichment_status TEXT NOT NULL DEFAULT 'NONE'")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS rejected_count INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS empty_pages_count INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS error_reason TEXT")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS expected_team_ids_json JSONB")
                # Provider-specific coverage metadata. `coverage_unit` names what
                # expected_pages/pages_completed actually count for this dataset
                # (e.g. 'api_pages', 'espn_months', 'single_shot'), and
                # `provider_coverage_json` records per-provider progress so nine
                # ESPN monthly scoreboards are never described as one API page.
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS coverage_unit TEXT NOT NULL DEFAULT 'pages'")
                cur.execute("ALTER TABLE historical_datasets ADD COLUMN IF NOT EXISTS provider_coverage_json JSONB")
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = 'historical_datasets_pkey'
                        ) AND NOT EXISTS (
                            SELECT 1 FROM pg_constraint c
                            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                            WHERE c.conname = 'historical_datasets_pkey' AND a.attname = 'sport'
                        ) THEN
                            ALTER TABLE historical_datasets DROP CONSTRAINT historical_datasets_pkey;
                            ALTER TABLE historical_datasets ADD PRIMARY KEY (sport, league_id, season);
                        END IF;
                    END $$;
                    """
                )

                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS historical_basketball_games (
                        game_id BIGINT NOT NULL,
                        league_id BIGINT NOT NULL,
                        season INTEGER NOT NULL,
                        game_date TEXT NOT NULL,
                        status_short TEXT,
                        home_team_id BIGINT,
                        away_team_id BIGINT,
                        home_team TEXT,
                        away_team TEXT,
                        home_points INTEGER,
                        away_points INTEGER,
                        raw_json JSONB NOT NULL,
                        source TEXT NOT NULL DEFAULT 'api_basketball',
                        fetched_at TEXT NOT NULL,
                        PRIMARY KEY (source, game_id)
                    )
                    """
                )
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = 'historical_basketball_games_pkey'
                        ) AND NOT EXISTS (
                            SELECT 1 FROM pg_constraint c
                            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                            WHERE c.conname = 'historical_basketball_games_pkey' AND a.attname = 'source'
                        ) THEN
                            ALTER TABLE historical_basketball_games DROP CONSTRAINT historical_basketball_games_pkey;
                            ALTER TABLE historical_basketball_games ADD PRIMARY KEY (source, game_id);
                        END IF;
                    END $$;
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hist_basketball_league_season ON historical_basketball_games (league_id, season)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hist_basketball_league_season_date ON historical_basketball_games (league_id, season, game_date)"
                )

                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS backtest_runs (
                        run_id TEXT PRIMARY KEY,
                        sport TEXT NOT NULL,
                        league_id BIGINT NOT NULL,
                        season INTEGER NOT NULL,
                        dataset_identity TEXT,
                        model_version TEXT,
                        feature_version TEXT,
                        calibration_version TEXT,
                        dataset_fixture_count INTEGER NOT NULL,
                        sample_size INTEGER NOT NULL,
                        min_prior_matches INTEGER NOT NULL,
                        sample_seed INTEGER,
                        selected_count INTEGER NOT NULL,
                        graded_count INTEGER NOT NULL,
                        accuracy DOUBLE PRECISION,
                        brier_score DOUBLE PRECISION,
                        log_loss DOUBLE PRECISION,
                        ece DOUBLE PRECISION,
                        enrichment_status TEXT DEFAULT 'NONE',
                        started_at TEXT NOT NULL,
                        completed_at TEXT NOT NULL,
                        evaluation_json JSONB,
                        code_version TEXT,
                        season_start INTEGER,
                        season_end INTEGER,
                        evaluation_mode TEXT,
                        fixture_selection TEXT
                    )
                    """
                )
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS model_version TEXT")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS feature_version TEXT")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS calibration_version TEXT")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS season_start INTEGER")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS season_end INTEGER")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS evaluation_mode TEXT")
                cur.execute("ALTER TABLE backtest_runs ADD COLUMN IF NOT EXISTS fixture_selection TEXT")
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS backtest_market_metrics (
                        id SERIAL PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
                        sport TEXT NOT NULL,
                        market_key TEXT NOT NULL,
                        sample_count INTEGER NOT NULL,
                        accuracy DOUBLE PRECISION,
                        brier_score DOUBLE PRECISION,
                        log_loss DOUBLE PRECISION,
                        ece DOUBLE PRECISION,
                        metrics_json JSONB
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_backtest_market_metrics_run_id ON backtest_market_metrics (run_id)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS operation_requests (
                        request_id TEXT PRIMARY KEY,
                        telegram_update_id TEXT,
                        chat_id TEXT NOT NULL,
                        operation TEXT NOT NULL,
                        sport TEXT,
                        parameters_json JSONB,
                        status TEXT NOT NULL DEFAULT 'QUEUED',
                        github_run_id TEXT,
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        completed_at TEXT,
                        error_code TEXT,
                        error_message TEXT,
                        result_summary_json JSONB
                    )
                    """
                )
                # Migration: remove duplicate non-null telegram_update_id deterministically before creating partial unique index
                cur.execute(
                    """
                    WITH duplicates AS (
                        SELECT request_id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY telegram_update_id
                                   ORDER BY created_at ASC, request_id ASC
                               ) as rn
                        FROM operation_requests
                        WHERE telegram_update_id IS NOT NULL
                    )
                    DELETE FROM operation_requests
                    WHERE request_id IN (
                        SELECT request_id FROM duplicates WHERE rn > 1
                    )
                    """
                )
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_operation_requests_update_id_unique ON operation_requests (telegram_update_id) WHERE telegram_update_id IS NOT NULL"
                )
            conn.commit()

        else:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fixture_id INTEGER UNIQUE,
                    match_date TEXT,
                    home_team TEXT,
                    away_team TEXT,
                    league TEXT,
                    markets_json TEXT,
                    confidence_label TEXT,
                    top_pick TEXT,
                    top_probability REAL,
                    odds_comparison_json TEXT,
                    actual_home_goals INTEGER,
                    actual_away_goals INTEGER,
                    top_pick_correct INTEGER,
                    home_team_id INTEGER,
                    away_team_id INTEGER,
                    prediction_context TEXT DEFAULT 'PRE_MATCH',
                    created_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS prediction_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fixture_id INTEGER NOT NULL,
                    prediction_timestamp TEXT NOT NULL,
                    kickoff_at TEXT,
                    sport TEXT NOT NULL DEFAULT 'football',
                    league_id INTEGER,
                    season INTEGER,
                    canonical_home_id TEXT,
                    canonical_away_id TEXT,
                    home_team TEXT,
                    away_team TEXT,
                    prediction_context TEXT NOT NULL DEFAULT 'PRE_MATCH',
                    model_version TEXT,
                    feature_version TEXT,
                    calibration_version TEXT,
                    data_cutoff_timestamp TEXT,
                    markets_json TEXT NOT NULL,
                    features_json TEXT,
                    confidence_json TEXT,
                    quality_gate TEXT,
                    reason_codes_json TEXT,
                    odds_comparison_json TEXT,
                    edge REAL,
                    ev REAL,
                    uncertainty_state TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_fid_ts ON prediction_snapshots (fixture_id, prediction_timestamp)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_lg_kickoff ON prediction_snapshots (league_id, kickoff_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pred_snapshots_sp_kickoff ON prediction_snapshots (sport, kickoff_at)"
            )
            _ensure_column_sqlite(conn, "predictions", "home_team_id", "INTEGER")
            _ensure_column_sqlite(conn, "predictions", "away_team_id", "INTEGER")
            _ensure_column_sqlite(conn, "predictions", "prediction_context", "TEXT DEFAULT 'PRE_MATCH'")
            _ensure_column_sqlite(conn, "predictions", "model_version", "TEXT")
            _ensure_column_sqlite(conn, "predictions", "feature_version", "TEXT")
            _ensure_column_sqlite(conn, "predictions", "calibration_version", "TEXT")
            _ensure_column_sqlite(conn, "predictions", "quality_gate", "TEXT")
            _ensure_column_sqlite(conn, "predictions", "reason_codes_json", "TEXT")
            _ensure_column_sqlite(conn, "predictions", "edge", "REAL")
            _ensure_column_sqlite(conn, "predictions", "ev", "REAL")
            _ensure_column_sqlite(conn, "predictions", "uncertainty_state", "TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS elo_ratings (
                    team_id INTEGER PRIMARY KEY,
                    team_name TEXT,
                    rating REAL,
                    updated_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS basketball_predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id INTEGER UNIQUE,
                    game_date TEXT,
                    home_team TEXT,
                    away_team TEXT,
                    league TEXT,
                    markets_json TEXT,
                    confidence_label TEXT,
                    top_pick TEXT,
                    top_probability REAL,
                    actual_home_points INTEGER,
                    actual_away_points INTEGER,
                    top_pick_correct INTEGER,
                    prediction_context TEXT DEFAULT 'PRE_MATCH',
                    created_at TEXT
                )
                """
            )
            _ensure_column_sqlite(conn, "basketball_predictions", "prediction_context", "TEXT DEFAULT 'PRE_MATCH'")
            _ensure_column_sqlite(conn, "basketball_predictions", "model_version", "TEXT")
            _ensure_column_sqlite(conn, "basketball_predictions", "feature_version", "TEXT")
            _ensure_column_sqlite(conn, "basketball_predictions", "calibration_version", "TEXT")
            _ensure_column_sqlite(conn, "basketball_predictions", "quality_gate", "TEXT")
            _ensure_column_sqlite(conn, "basketball_predictions", "reason_codes_json", "TEXT")
            _ensure_column_sqlite(conn, "basketball_predictions", "edge", "REAL")
            _ensure_column_sqlite(conn, "basketball_predictions", "ev", "REAL")
            _ensure_column_sqlite(conn, "basketball_predictions", "uncertainty_state", "TEXT")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT,
                    role TEXT,
                    text TEXT,
                    timestamp TEXT,
                    created_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_cache (
                    cache_key TEXT PRIMARY KEY,
                    endpoint TEXT,
                    request_params TEXT,
                    response_payload TEXT,
                    fetched_at TEXT,
                    expires_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quota_ledger_status (
                    id INTEGER PRIMARY KEY,
                    is_corrupted INTEGER NOT NULL DEFAULT 0,
                    corrupted_at TEXT,
                    reason TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO quota_ledger_status (id, is_corrupted)
                VALUES (1, 0)
                ON CONFLICT (id) DO NOTHING
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_request_counts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT,
                    request_timestamp TEXT,
                    request_date TEXT,
                    endpoint TEXT,
                    request_type TEXT DEFAULT 'historical'
                )
                """
            )
            _ensure_column_sqlite(conn, "api_request_counts", "request_type", "TEXT DEFAULT 'historical'")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS historical_fixtures (
                    fixture_id INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'api_football',
                    league_id INTEGER NOT NULL,
                    season INTEGER NOT NULL,
                    kickoff_at TEXT NOT NULL,
                    status_short TEXT,
                    home_team_id INTEGER,
                    away_team_id INTEGER,
                    canonical_home_id TEXT,
                    canonical_away_id TEXT,
                    home_team TEXT,
                    away_team TEXT,
                    home_goals INTEGER,
                    away_goals INTEGER,
                    raw_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (source, fixture_id)
                )
                """
            )
            _ensure_column_sqlite(conn, "historical_fixtures", "canonical_home_id", "TEXT")
            _ensure_column_sqlite(conn, "historical_fixtures", "canonical_away_id", "TEXT")

            hf_info = conn.execute("PRAGMA table_info(historical_fixtures)").fetchall()
            hf_pk_cols = [row[1] for row in hf_info if row[5] > 0]
            if hf_pk_cols and "source" not in hf_pk_cols:
                try:
                    conn.execute("ALTER TABLE historical_fixtures RENAME TO historical_fixtures_old")
                    conn.execute(
                        """
                        CREATE TABLE historical_fixtures (
                            fixture_id INTEGER NOT NULL,
                            source TEXT NOT NULL DEFAULT 'api_football',
                            league_id INTEGER NOT NULL,
                            season INTEGER NOT NULL,
                            kickoff_at TEXT NOT NULL,
                            status_short TEXT,
                            home_team_id INTEGER,
                            away_team_id INTEGER,
                            canonical_home_id TEXT,
                            canonical_away_id TEXT,
                            home_team TEXT,
                            away_team TEXT,
                            home_goals INTEGER,
                            away_goals INTEGER,
                            raw_json TEXT NOT NULL,
                            fetched_at TEXT NOT NULL,
                            PRIMARY KEY (source, fixture_id)
                        )
                        """
                    )
                    old_hf_cols = {row[1] for row in conn.execute("PRAGMA table_info(historical_fixtures_old)").fetchall()}
                    src_expr = "COALESCE(source, 'api_football')" if "source" in old_hf_cols else "'api_football'"
                    c_home_expr = "canonical_home_id" if "canonical_home_id" in old_hf_cols else "NULL"
                    c_away_expr = "canonical_away_id" if "canonical_away_id" in old_hf_cols else "NULL"

                    conn.execute(
                        f"""
                        INSERT OR IGNORE INTO historical_fixtures (
                            fixture_id, source, league_id, season, kickoff_at, status_short,
                            home_team_id, away_team_id, canonical_home_id, canonical_away_id,
                            home_team, away_team, home_goals, away_goals, raw_json, fetched_at
                        )
                        SELECT fixture_id, {src_expr}, league_id, season, kickoff_at, status_short,
                               home_team_id, away_team_id, {c_home_expr}, {c_away_expr},
                               home_team, away_team, home_goals, away_goals, raw_json, fetched_at
                        FROM historical_fixtures_old
                        """
                    )
                    conn.execute("DROP TABLE historical_fixtures_old")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS team_identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sport TEXT NOT NULL DEFAULT 'football',
                    canonical_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    provider_team_id TEXT NOT NULL,
                    normalized_name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    league_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (sport, provider, provider_team_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_team_identities_canonical ON team_identities (sport, canonical_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_team_identities_norm_name ON team_identities (sport, normalized_name, league_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hist_fixtures_league_season ON historical_fixtures (league_id, season)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hist_fixtures_league_season_kickoff ON historical_fixtures (league_id, season, kickoff_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS historical_fixture_enrichment (
                    fixture_id INTEGER NOT NULL,
                    raw_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'api_football',
                    home_shots REAL,
                    away_shots REAL,
                    home_shots_on_target REAL,
                    away_shots_on_target REAL,
                    home_corners REAL,
                    away_corners REAL,
                    home_yellow_cards REAL,
                    away_yellow_cards REAL,
                    home_red_cards REAL,
                    away_red_cards REAL,
                    home_possession REAL,
                    away_possession REAL,
                    home_xg REAL,
                    away_xg REAL,
                    field_mask TEXT,
                    provider_version TEXT,
                    PRIMARY KEY (source, fixture_id)
                )
                """
            )

            for column_name, column_type in (
                ("home_shots", "REAL"), ("away_shots", "REAL"),
                ("home_shots_on_target", "REAL"), ("away_shots_on_target", "REAL"),
                ("home_corners", "REAL"), ("away_corners", "REAL"),
                ("home_yellow_cards", "REAL"), ("away_yellow_cards", "REAL"),
                ("home_red_cards", "REAL"), ("away_red_cards", "REAL"),
                ("home_possession", "REAL"), ("away_possession", "REAL"),
                ("home_xg", "REAL"), ("away_xg", "REAL"),
                ("field_mask", "TEXT"), ("provider_version", "TEXT"),
            ):
                _ensure_column_sqlite(conn, "historical_fixture_enrichment", column_name, column_type)

            hfe_info = conn.execute("PRAGMA table_info(historical_fixture_enrichment)").fetchall()
            hfe_pk_cols = [row[1] for row in hfe_info if row[5] > 0]
            if hfe_pk_cols and "source" not in hfe_pk_cols:
                try:
                    conn.execute("ALTER TABLE historical_fixture_enrichment RENAME TO historical_fixture_enrichment_old")
                    conn.execute(
                        """
                        CREATE TABLE historical_fixture_enrichment (
                            fixture_id INTEGER NOT NULL,
                            raw_json TEXT NOT NULL,
                            fetched_at TEXT NOT NULL,
                            source TEXT NOT NULL DEFAULT 'api_football',
                            home_shots REAL, away_shots REAL,
                            home_shots_on_target REAL, away_shots_on_target REAL,
                            home_corners REAL, away_corners REAL,
                            home_yellow_cards REAL, away_yellow_cards REAL,
                            home_red_cards REAL, away_red_cards REAL,
                            home_possession REAL, away_possession REAL,
                            home_xg REAL, away_xg REAL,
                            field_mask TEXT, provider_version TEXT,
                            PRIMARY KEY (source, fixture_id)
                        )
                        """
                    )
                    old_hfe_cols = {row[1] for row in conn.execute("PRAGMA table_info(historical_fixture_enrichment_old)").fetchall()}
                    src_expr = "COALESCE(source, 'api_football')" if "source" in old_hfe_cols else "'api_football'"

                    conn.execute(
                        f"""
                        INSERT OR IGNORE INTO historical_fixture_enrichment (
                            fixture_id, raw_json, fetched_at, source
                        )
                        SELECT fixture_id, raw_json, fetched_at, {src_expr}
                        FROM historical_fixture_enrichment_old
                        """
                    )
                    conn.execute("DROP TABLE historical_fixture_enrichment_old")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS historical_datasets (
                    sport TEXT NOT NULL DEFAULT 'football',
                    league_id INTEGER NOT NULL,
                    season INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'INCOMPLETE',
                    fixture_count INTEGER NOT NULL DEFAULT 0,
                    expected_pages INTEGER NOT NULL DEFAULT 0,
                    pages_completed INTEGER NOT NULL DEFAULT 0,
                    acquisition_complete INTEGER NOT NULL DEFAULT 0,
                    enrichment_status TEXT NOT NULL DEFAULT 'NONE',
                    rejected_count INTEGER NOT NULL DEFAULT 0,
                    empty_pages_count INTEGER NOT NULL DEFAULT 0,
                    completed_at TEXT,
                    updated_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'api_football',
                    error_reason TEXT,
                    PRIMARY KEY (sport, league_id, season)
                )
                """
            )
            _ensure_column_sqlite(conn, "historical_datasets", "sport", "TEXT NOT NULL DEFAULT 'football'")
            _ensure_column_sqlite(conn, "historical_datasets", "expected_pages", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column_sqlite(conn, "historical_datasets", "pages_completed", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column_sqlite(conn, "historical_datasets", "acquisition_complete", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column_sqlite(conn, "historical_datasets", "enrichment_status", "TEXT NOT NULL DEFAULT 'NONE'")
            _ensure_column_sqlite(conn, "historical_datasets", "rejected_count", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column_sqlite(conn, "historical_datasets", "empty_pages_count", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column_sqlite(conn, "historical_datasets", "error_reason", "TEXT")
            _ensure_column_sqlite(conn, "historical_datasets", "expected_team_ids_json", "TEXT")
            _ensure_column_sqlite(conn, "historical_datasets", "coverage_unit", "TEXT NOT NULL DEFAULT 'pages'")
            _ensure_column_sqlite(conn, "historical_datasets", "provider_coverage_json", "TEXT")

            tbl_info = conn.execute("PRAGMA table_info(historical_datasets)").fetchall()
            col_names = [row[1] for row in tbl_info]
            pk_cols = [row[1] for row in tbl_info if row[5] > 0]
            if pk_cols and ("sport" not in pk_cols or "rejected_count" not in col_names or "empty_pages_count" not in col_names):
                try:
                    conn.execute("ALTER TABLE historical_datasets RENAME TO historical_datasets_old")
                    conn.execute(
                        """
                        CREATE TABLE historical_datasets (
                            sport TEXT NOT NULL DEFAULT 'football',
                            league_id INTEGER NOT NULL,
                            season INTEGER NOT NULL,
                            status TEXT NOT NULL DEFAULT 'INCOMPLETE',
                            fixture_count INTEGER NOT NULL DEFAULT 0,
                            expected_pages INTEGER NOT NULL DEFAULT 0,
                            pages_completed INTEGER NOT NULL DEFAULT 0,
                            acquisition_complete INTEGER NOT NULL DEFAULT 0,
                            enrichment_status TEXT NOT NULL DEFAULT 'NONE',
                            rejected_count INTEGER NOT NULL DEFAULT 0,
                            empty_pages_count INTEGER NOT NULL DEFAULT 0,
                            completed_at TEXT,
                            updated_at TEXT NOT NULL,
                            source TEXT NOT NULL DEFAULT 'api_football',
                            error_reason TEXT,
                            PRIMARY KEY (sport, league_id, season)
                        )
                        """
                    )
                    old_cols = {row[1] for row in conn.execute("PRAGMA table_info(historical_datasets_old)").fetchall()}
                    sport_expr = "COALESCE(sport, 'football')" if "sport" in old_cols else "'football'"
                    exp_expr = "expected_pages" if "expected_pages" in old_cols else "0"
                    pc_expr = "pages_completed" if "pages_completed" in old_cols else "0"
                    ac_expr = "acquisition_complete" if "acquisition_complete" in old_cols else "0"
                    es_expr = "COALESCE(enrichment_status, 'NONE')" if "enrichment_status" in old_cols else "'NONE'"
                    rej_expr = "COALESCE(rejected_count, 0)" if "rejected_count" in old_cols else "0"
                    epc_expr = "COALESCE(empty_pages_count, 0)" if "empty_pages_count" in old_cols else "0"
                    err_expr = "error_reason" if "error_reason" in old_cols else "NULL"
                    comp_expr = "completed_at" if "completed_at" in old_cols else "NULL"
                    upd_expr = "updated_at" if "updated_at" in old_cols else "datetime('now')"
                    src_expr = "COALESCE(source, 'api_football')" if "source" in old_cols else "'api_football'"

                    conn.execute(
                        f"""
                        INSERT OR IGNORE INTO historical_datasets (
                            sport, league_id, season, status, fixture_count, expected_pages,
                            pages_completed, acquisition_complete, enrichment_status, rejected_count,
                            empty_pages_count, completed_at, updated_at, source, error_reason
                        )
                        SELECT {sport_expr}, league_id, season, status, fixture_count, {exp_expr},
                               {pc_expr}, {ac_expr}, {es_expr}, {rej_expr}, {epc_expr},
                               {comp_expr}, {upd_expr}, {src_expr}, {err_expr}
                        FROM historical_datasets_old
                        """
                    )
                    conn.execute("DROP TABLE historical_datasets_old")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS historical_basketball_games (
                    game_id INTEGER NOT NULL,
                    league_id INTEGER NOT NULL,
                    season INTEGER NOT NULL,
                    game_date TEXT NOT NULL,
                    status_short TEXT,
                    home_team_id INTEGER,
                    away_team_id INTEGER,
                    home_team TEXT,
                    away_team TEXT,
                    home_points INTEGER,
                    away_points INTEGER,
                    raw_json TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'api_basketball',
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (source, game_id)
                )
                """
            )

            hbg_info = conn.execute("PRAGMA table_info(historical_basketball_games)").fetchall()
            hbg_pk_cols = [row[1] for row in hbg_info if row[5] > 0]
            if hbg_pk_cols and "source" not in hbg_pk_cols:
                try:
                    conn.execute("ALTER TABLE historical_basketball_games RENAME TO historical_basketball_games_old")
                    conn.execute(
                        """
                        CREATE TABLE historical_basketball_games (
                            game_id INTEGER NOT NULL,
                            league_id INTEGER NOT NULL,
                            season INTEGER NOT NULL,
                            game_date TEXT NOT NULL,
                            status_short TEXT,
                            home_team_id INTEGER,
                            away_team_id INTEGER,
                            home_team TEXT,
                            away_team TEXT,
                            home_points INTEGER,
                            away_points INTEGER,
                            raw_json TEXT NOT NULL,
                            source TEXT NOT NULL DEFAULT 'api_basketball',
                            fetched_at TEXT NOT NULL,
                            PRIMARY KEY (source, game_id)
                        )
                        """
                    )
                    old_hbg_cols = {row[1] for row in conn.execute("PRAGMA table_info(historical_basketball_games_old)").fetchall()}
                    src_expr = "COALESCE(source, 'api_basketball')" if "source" in old_hbg_cols else "'api_basketball'"

                    conn.execute(
                        f"""
                        INSERT OR IGNORE INTO historical_basketball_games (
                            game_id, league_id, season, game_date, status_short,
                            home_team_id, away_team_id, home_team, away_team,
                            home_points, away_points, raw_json, source, fetched_at
                        )
                        SELECT game_id, league_id, season, game_date, status_short,
                               home_team_id, away_team_id, home_team, away_team,
                               home_points, away_points, raw_json, {src_expr}, fetched_at
                        FROM historical_basketball_games_old
                        """
                    )
                    conn.execute("DROP TABLE historical_basketball_games_old")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hist_basketball_league_season ON historical_basketball_games (league_id, season)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hist_basketball_league_season_date ON historical_basketball_games (league_id, season, game_date)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backtest_runs (
                    run_id TEXT PRIMARY KEY,
                    sport TEXT NOT NULL,
                    league_id INTEGER NOT NULL,
                    season INTEGER NOT NULL,
                    dataset_identity TEXT,
                    model_version TEXT,
                    feature_version TEXT,
                    calibration_version TEXT,
                    dataset_fixture_count INTEGER NOT NULL,
                    sample_size INTEGER NOT NULL,
                    min_prior_matches INTEGER NOT NULL,
                    sample_seed INTEGER,
                    selected_count INTEGER NOT NULL,
                    graded_count INTEGER NOT NULL,
                    accuracy REAL,
                    brier_score REAL,
                    log_loss REAL,
                    ece REAL,
                    enrichment_status TEXT DEFAULT 'NONE',
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    evaluation_json TEXT,
                    code_version TEXT,
                    season_start INTEGER,
                    season_end INTEGER,
                    evaluation_mode TEXT,
                    fixture_selection TEXT
                )
                """
            )
            _ensure_column_sqlite(conn, "backtest_runs", "model_version", "TEXT")
            _ensure_column_sqlite(conn, "backtest_runs", "feature_version", "TEXT")
            _ensure_column_sqlite(conn, "backtest_runs", "calibration_version", "TEXT")
            _ensure_column_sqlite(conn, "backtest_runs", "season_start", "INTEGER")
            _ensure_column_sqlite(conn, "backtest_runs", "season_end", "INTEGER")
            _ensure_column_sqlite(conn, "backtest_runs", "evaluation_mode", "TEXT")
            _ensure_column_sqlite(conn, "backtest_runs", "fixture_selection", "TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backtest_market_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES backtest_runs(run_id) ON DELETE CASCADE,
                    sport TEXT NOT NULL,
                    market_key TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    accuracy REAL,
                    brier_score REAL,
                    log_loss REAL,
                    ece REAL,
                    metrics_json TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_backtest_market_metrics_run_id ON backtest_market_metrics (run_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operation_requests (
                    request_id TEXT PRIMARY KEY,
                    telegram_update_id TEXT,
                    chat_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    sport TEXT,
                    parameters_json TEXT,
                    status TEXT NOT NULL DEFAULT 'QUEUED',
                    github_run_id TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    result_summary_json TEXT
                )
                """
            )
            # Migration: remove duplicate non-null telegram_update_id before creating partial unique index
            conn.execute(
                """
                DELETE FROM operation_requests
                WHERE telegram_update_id IS NOT NULL
                  AND rowid NOT IN (
                      SELECT MIN(rowid)
                      FROM operation_requests
                      WHERE telegram_update_id IS NOT NULL
                      GROUP BY telegram_update_id
                  )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_operation_requests_update_id_unique ON operation_requests (telegram_update_id) WHERE telegram_update_id IS NOT NULL"
            )
            conn.commit()

    except Exception:
        if db_type == "postgres":
            conn.rollback()
        else:
            conn.rollback()
        raise

    finally:
        conn.close()


def get_missing_enrichment_fields(fixture_ids, required_fields=None):
    """
    Check which statistical fields (e.g. xG, shots, corners, cards) are missing for given fixture IDs.
    Returns dict mapping fixture_id -> list of missing field names.
    """
    if required_fields is None:
        required_fields = ["xG", "shots", "corners", "cards"]

    stored = get_historical_enrichment(fixture_ids)
    missing_map = {}

    for fid in fixture_ids:
        try:
            num_fid = int(fid)
        except (TypeError, ValueError):
            continue

        item = stored.get(num_fid)
        missing = []
        if not item or not isinstance(item, dict):
            missing = list(required_fields)
        else:
            stats = item.get("statistics") or item.get("stats") or {}
            if not isinstance(stats, dict):
                missing = list(required_fields)
            else:
                for field in required_fields:
                    if stats.get(field) is None:
                        missing.append(field)
        missing_map[num_fid] = missing

    return missing_map


def get_team_historical_fixtures(
    canonical_team_id,
    cutoff=None,
    limit=30,
    league_id=None,
    include_reconciliation_candidates=False,
):
    """
    Retrieve stored historical fixtures for a team by canonical_team_id across all competitions or specific league.
    Returns chronological list of reconstructed fixture dicts.

    Annotated legacy duplicate candidates are excluded by default, before LIMIT is
    applied, so retained evidence cannot displace genuine team history. Opt in only
    for physical inventory or reconciliation.
    """
    if not canonical_team_id:
        return []

    conn, db_type = _connect()

    try:
        where_clauses = ["(canonical_home_id = %s OR canonical_away_id = %s)"]
        query_params = [canonical_team_id, canonical_team_id]

        if cutoff:
            where_clauses.append("kickoff_at < %s")
            query_params.append(cutoff)

        if league_id:
            where_clauses.append("league_id = %s")
            query_params.append(league_id)

        if not include_reconciliation_candidates:
            where_clauses.append(_historical_duplicate_candidate_predicate(db_type))

        where_str = " AND ".join(where_clauses)

        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id
                    FROM historical_fixtures
                    WHERE {where_str}
                    ORDER BY kickoff_at DESC
                    LIMIT %s
                    """,
                    query_params + [limit],
                )
                rows = cur.fetchall()
        else:
            q_sqlite = where_str.replace("%s", "?")
            try:
                rows = conn.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id
                    FROM historical_fixtures
                    WHERE {q_sqlite}
                    ORDER BY kickoff_at DESC
                    LIMIT ?
                    """,
                    query_params + [limit],
                ).fetchall()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                rows = conn.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id
                    FROM historical_fixtures
                    WHERE {q_sqlite}
                    ORDER BY kickoff_at DESC
                    LIMIT ?
                    """,
                    query_params + [limit],
                ).fetchall()

        fixtures = []
        for row in reversed(rows):  # Return chronological order (oldest to newest)
            payload = _json_loads(row[0])
            if isinstance(payload, dict):
                if row[1]:
                    payload["canonical_home_id"] = row[1]
                if row[2]:
                    payload["canonical_away_id"] = row[2]
                fixtures.append(payload)

        return fixtures

    finally:
        conn.close()


# ----------------------------------------------------------------------
# Historical Basketball Storage Functions
# ----------------------------------------------------------------------


def validate_historical_basketball_game(item, target_league_id=None, target_season=None, cutoff=None, require_completed=False):
    """
    Validate a raw historical basketball game item against ingestion rules.
    """
    if not isinstance(item, dict):
        return False, "game_item_not_dict", None

    gid = _parse_strict_int(item.get("id"))
    if gid is None or gid <= 0:
        return False, "missing_invalid_or_non_positive_game_id", None

    date_str = item.get("date")
    if not date_str or not isinstance(date_str, str):
        return False, "missing_game_date", None

    import time_utils
    if cutoff is not None:
        if not time_utils.is_strictly_before(date_str, cutoff):
            return False, "game_date_not_before_cutoff", None

    teams_obj = item.get("teams")
    if not isinstance(teams_obj, dict):
        return False, "missing_or_invalid_teams_object", None

    home_obj = teams_obj.get("home")
    away_obj = teams_obj.get("away")
    if not isinstance(home_obj, dict) or not isinstance(away_obj, dict):
        return False, "missing_home_or_away_team_object", None

    h_id = _parse_strict_int(home_obj.get("id"))
    a_id = _parse_strict_int(away_obj.get("id"))

    if h_id is None or h_id <= 0:
        return False, "missing_invalid_or_non_positive_home_team_id", None
    if a_id is None or a_id <= 0:
        return False, "missing_invalid_or_non_positive_away_team_id", None

    if h_id == a_id:
        return False, "identical_home_and_away_team_ids", None

    h_name = home_obj.get("name")
    away_name = away_obj.get("name")
    if not isinstance(h_name, str) or not h_name.strip():
        return False, "missing_or_empty_home_team_name", None
    if not isinstance(away_name, str) or not away_name.strip():
        return False, "missing_or_empty_away_team_name", None

    league_obj = item.get("league")
    if isinstance(league_obj, dict):
        raw_p_league_id = league_obj.get("id")
        if raw_p_league_id is not None:
            p_league_id = _parse_strict_int(raw_p_league_id)
            if p_league_id is None:
                return False, "invalid_payload_league_id", None
            if target_league_id is not None and p_league_id != target_league_id:
                return False, f"conflicting_league_id ({p_league_id} != {target_league_id})", None

        raw_p_season = league_obj.get("season")
        if raw_p_season is not None:
            p_season = _parse_strict_int(raw_p_season)
            if p_season is None:
                return False, "invalid_payload_season", None
            if target_season is not None and str(p_season) != str(target_season):
                return False, f"conflicting_season ({p_season} != {target_season})", None

    status_obj = item.get("status")
    status_short = None
    status_long = None
    status_completed_flag = False
    if isinstance(status_obj, dict):
        s_short = status_obj.get("short")
        if isinstance(s_short, str):
            status_short = s_short.upper().strip()
        s_long = status_obj.get("long")
        if isinstance(s_long, str):
            status_long = s_long.upper().strip()

        type_obj = status_obj.get("type")
        if isinstance(type_obj, dict):
            status_completed_flag = type_obj.get("completed") is True
        elif isinstance(status_obj.get("completed"), bool):
            status_completed_flag = status_obj.get("completed") is True

    is_completed = (
        status_completed_flag
        or (status_short in ("FT", "AOT", "FINAL", "FINAL/OT"))
        or (status_long in ("GAME FINISHED", "FINISHED", "FINAL", "AFTER OVER TIME"))
    )

    if require_completed and not is_completed:
        return False, f"game_not_completed (status={status_short or status_long or 'UNKNOWN'})", None

    scores_obj = item.get("scores")
    h_pts = None
    a_pts = None
    if isinstance(scores_obj, dict):
        home_score = scores_obj.get("home")
        away_score = scores_obj.get("away")
        raw_h_pts = home_score.get("total") if isinstance(home_score, dict) else home_score
        raw_a_pts = away_score.get("total") if isinstance(away_score, dict) else away_score

        if raw_h_pts is not None:
            h_pts = _parse_strict_int(raw_h_pts)
            if h_pts is None or h_pts < 0:
                return False, "invalid_or_negative_home_points", None

        if raw_a_pts is not None:
            a_pts = _parse_strict_int(raw_a_pts)
            if a_pts is None or a_pts < 0:
                return False, "invalid_or_negative_away_points", None

    if is_completed:
        if h_pts is None or a_pts is None:
            return False, f"completed_game_missing_points (status={status_short or status_long})", None

    normalized = dict(item)
    normalized["id"] = gid
    return True, "valid", normalized


def _basketball_missing_value(value):
    """
    Return True when a persisted value is absent or an explicit unknown.

    An explicit unknown (empty string, "unknown", "unclassified") is treated as
    missing so a later verified provider value can fill it. Any other value is a
    real fact and is never treated as missing.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == "" or value.strip().lower() in {"unknown", "unclassified", "null", "none"}
    return False


def _basketball_points(side_obj):
    """Return the points total from either ``{"total": n}`` or a bare value."""
    if isinstance(side_obj, dict):
        return side_obj.get("total")
    return side_obj


def _basketball_row_values(item):
    """Extract the persisted column values from a game payload (raw or merged)."""
    status_obj = item.get("status") if isinstance(item.get("status"), dict) else {}
    teams = item.get("teams") if isinstance(item.get("teams"), dict) else {}
    home = teams.get("home") if isinstance(teams.get("home"), dict) else {}
    away = teams.get("away") if isinstance(teams.get("away"), dict) else {}
    scores = item.get("scores") if isinstance(item.get("scores"), dict) else {}

    status_short = status_obj.get("short")
    home_name = home.get("name")
    away_name = away.get("name")

    return {
        "game_date": str(item.get("date", "")),
        "status_short": status_short if isinstance(status_short, str) else "",
        "home_team_id": home.get("id"),
        "away_team_id": away.get("id"),
        "home_team": home_name if isinstance(home_name, str) else "",
        "away_team": away_name if isinstance(away_name, str) else "",
        "home_points": _basketball_points(scores.get("home")),
        "away_points": _basketball_points(scores.get("away")),
        "raw_json": _json_dumps(item, "raw_json"),
    }


def _basketball_provenance_payload(item):
    """Collect the provider-native metadata a record carries on itself."""
    provenance = item.get("provider_provenance") if isinstance(item.get("provider_provenance"), dict) else {}
    payload = dict(provenance)
    for key in ("season_type", "season_type_id", "season_slug", "stage", "game_type", "season_stage"):
        if key not in payload and item.get(key) is not None:
            payload[key] = item.get(key)
    return payload


def merge_historical_basketball_game_metadata(existing_item, incoming_item):
    """
    Merge verified provider metadata into an already persisted basketball game.

    Returns ``(merged_item, added_fields, conflicts)``.

    This is the enrichment rule for an existing ``(source, game_id)`` row and is
    deliberately conservative and idempotent:

    - game id, source, league, season, date and already valid scores are
      preserved and never rewritten by a re-acquisition;
    - a field is added only when it is missing (or an explicit unknown) on the
      persisted row, so a verified value is never replaced by a null,
      unclassified or merely different value;
    - a conflicting incoming value is recorded as a diagnostic and discarded;
    - provider provenance is merged key by key, so an unclassified phase can be
      upgraded to a verified one and never the reverse;
    - every applied enrichment is appended to ``enrichment_history`` so the
      change keeps an auditable provenance trail.
    """
    import copy

    existing_item = existing_item if isinstance(existing_item, dict) else {}
    incoming_item = incoming_item if isinstance(incoming_item, dict) else {}

    merged = copy.deepcopy(existing_item)
    added = []
    conflicts = []

    def _note_conflict(field, kept, discarded):
        conflicts.append({"field": field, "kept": kept, "discarded": discarded})

    # Identity/date: the persisted row's date is authoritative once present.
    if _basketball_missing_value(merged.get("date")) and not _basketball_missing_value(incoming_item.get("date")):
        merged["date"] = incoming_item.get("date")
        added.append("date")
    elif (
        not _basketball_missing_value(merged.get("date"))
        and not _basketball_missing_value(incoming_item.get("date"))
        and str(merged.get("date")) != str(incoming_item.get("date"))
    ):
        _note_conflict("date", merged.get("date"), incoming_item.get("date"))

    # Teams: fill missing ids/names, never rewrite an established one.
    incoming_teams = incoming_item.get("teams") if isinstance(incoming_item.get("teams"), dict) else {}
    if not isinstance(merged.get("teams"), dict):
        merged["teams"] = {}
    for side in ("home", "away"):
        incoming_side = incoming_teams.get(side) if isinstance(incoming_teams.get(side), dict) else {}
        if not isinstance(merged["teams"].get(side), dict):
            merged["teams"][side] = {}
        existing_side = merged["teams"][side]
        for field in ("id", "name"):
            existing_value = existing_side.get(field)
            incoming_value = incoming_side.get(field)
            if _basketball_missing_value(existing_value) and not _basketball_missing_value(incoming_value):
                existing_side[field] = incoming_value
                added.append(f"teams.{side}.{field}")
            elif (
                not _basketball_missing_value(existing_value)
                and not _basketball_missing_value(incoming_value)
                and existing_value != incoming_value
            ):
                _note_conflict(f"teams.{side}.{field}", existing_value, incoming_value)

    # Scores: fill a missing total; a differing established score is a conflict.
    incoming_scores = incoming_item.get("scores") if isinstance(incoming_item.get("scores"), dict) else {}
    if not isinstance(merged.get("scores"), dict):
        merged["scores"] = {}
    for side in ("home", "away"):
        existing_total = _basketball_points(merged["scores"].get(side))
        incoming_total = _basketball_points(incoming_scores.get(side))
        if _basketball_missing_value(existing_total) and not _basketball_missing_value(incoming_total):
            existing_side = merged["scores"].get(side)
            if isinstance(existing_side, dict):
                existing_side["total"] = incoming_total
            elif existing_side is None:
                merged["scores"][side] = {"total": incoming_total}
            else:
                merged["scores"][side] = {"total": incoming_total}
            added.append(f"scores.{side}.total")
        elif (
            not _basketball_missing_value(existing_total)
            and not _basketball_missing_value(incoming_total)
            and existing_total != incoming_total
        ):
            _note_conflict(f"scores.{side}.total", existing_total, incoming_total)

    # Status: only a missing/short status is filled in.
    incoming_status = incoming_item.get("status") if isinstance(incoming_item.get("status"), dict) else {}
    if not isinstance(merged.get("status"), dict):
        merged["status"] = {}
    if _basketball_missing_value(merged["status"].get("short")) and not _basketball_missing_value(incoming_status.get("short")):
        merged["status"]["short"] = incoming_status.get("short")
        added.append("status.short")
    if _basketball_missing_value(merged["status"].get("long")) and not _basketball_missing_value(incoming_status.get("long")):
        merged["status"]["long"] = incoming_status.get("long")
        added.append("status.long")

    # Provider provenance: key-by-key, missing/unclassified upgraded only.
    incoming_provenance = _basketball_provenance_payload(incoming_item)
    if incoming_provenance:
        merged_provenance = merged.get("provider_provenance") if isinstance(merged.get("provider_provenance"), dict) else {}
        merged_provenance = dict(merged_provenance)
        for key, incoming_value in incoming_provenance.items():
            existing_value = merged_provenance.get(key)
            if _basketball_missing_value(existing_value) and not _basketball_missing_value(incoming_value):
                merged_provenance[key] = incoming_value
                added.append(f"provider_provenance.{key}")
            elif (
                not _basketball_missing_value(existing_value)
                and not _basketball_missing_value(incoming_value)
                and existing_value != incoming_value
            ):
                _note_conflict(f"provider_provenance.{key}", existing_value, incoming_value)
        if merged_provenance:
            merged["provider_provenance"] = merged_provenance

    if added:
        history = merged.get("enrichment_history") if isinstance(merged.get("enrichment_history"), list) else []
        history = history[-19:] + [
            {
                "at": _utc_now(),
                "fields": sorted(set(added)),
                "conflicts": conflicts[:10],
            }
        ]
        merged["enrichment_history"] = history

    return merged, sorted(set(added)), conflicts


def _fetch_existing_basketball_raw_json(conn, db_type, source, game_ids, chunk_size=400):
    """
    Return {game_id: raw_json} for the games of one page that already exist.

    One bounded read per chunk replaces one SELECT per game, so enrichment stays
    a fixed number of round trips for a page of any size. The composite
    (source, game_id) identity is preserved exactly.
    """
    existing = {}
    ordered_ids = [int(gid) for gid in game_ids]
    for start in range(0, len(ordered_ids), chunk_size):
        chunk = ordered_ids[start:start + chunk_size]
        if not chunk:
            continue
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT game_id, raw_json FROM historical_basketball_games "
                    "WHERE source = %s AND game_id = ANY(%s)",
                    (source, chunk),
                )
                for row_gid, row_raw in cur.fetchall():
                    existing[int(row_gid)] = row_raw
        else:
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT game_id, raw_json FROM historical_basketball_games "
                f"WHERE source = ? AND game_id IN ({placeholders})",
                [source] + chunk,
            ).fetchall()
            for row_gid, row_raw in rows:
                existing[int(row_gid)] = row_raw
    return existing


def save_historical_basketball_games(games, league_id, season, source="api_basketball", cutoff=None, require_completed=False):
    """
    Save historical basketball games into persistent storage.

    Idempotent by ``(source, game_id)``: a game that already exists is enriched
    (missing verified provider metadata is added, valid date/scores are kept)
    instead of being discarded by a conflict-ignoring insert.

    Inserts and metadata updates are each one batched statement per call. A page
    of 1,400 ESPN games therefore costs a fixed number of round trips rather than
    one per game; the caller can recover a season's phase metadata without
    turning the database connection into the bottleneck.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    if not isinstance(games, (list, tuple)):
        raise ValueError("games must be a list or tuple.")

    valid_games = []
    seen_ids = set()
    dup_count = 0
    rejected_count = 0
    rejection_reasons = {}

    for item in games:
        is_valid, reason, norm_item = validate_historical_basketball_game(
            item, target_league_id=league_id, target_season=season, cutoff=cutoff, require_completed=require_completed
        )
        if not is_valid:
            rejected_count += 1
            rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
            continue

        gid = norm_item["id"]
        if gid in seen_ids:
            dup_count += 1
            continue

        seen_ids.add(gid)
        valid_games.append((gid, norm_item))

    if not valid_games:
        return {
            "total": len(games),
            "valid": 0,
            "inserted": 0,
            "enriched": 0,
            "already_existing": 0,
            "duplicates_skipped": dup_count,
            "rejected_count": rejected_count,
            "rejection_reasons": rejection_reasons,
            "metadata_conflicts": {},
        }

    conn, db_type = _connect()
    now_str = _utc_now()
    inserted_count = 0
    enriched_count = 0
    existing_unchanged = 0
    conflict_counts = {}

    placeholder = "%s" if db_type == "postgres" else "?"
    update_sql = (
        "UPDATE historical_basketball_games SET "
        f"game_date = {placeholder}, status_short = {placeholder}, "
        f"home_team_id = {placeholder}, away_team_id = {placeholder}, "
        f"home_team = {placeholder}, away_team = {placeholder}, "
        f"home_points = {placeholder}, away_points = {placeholder}, "
        f"raw_json = {placeholder}, fetched_at = {placeholder} "
        f"WHERE source = {placeholder} AND game_id = {placeholder}"
    )

    try:
        # One bounded read for the whole page. The batch write below uses the
        # same pre-read to decide insert versus additive metadata enrichment.
        existing_raw_json = _fetch_existing_basketball_raw_json(
            conn, db_type, source, [gid for gid, _item in valid_games]
        )

        insert_rows = []
        update_rows = []
        for gid, item in valid_games:
            if gid not in existing_raw_json:
                values = _basketball_row_values(item)
                insert_rows.append((
                    gid, league_id, season, values["game_date"], values["status_short"],
                    values["home_team_id"], values["away_team_id"], values["home_team"], values["away_team"],
                    values["home_points"], values["away_points"], values["raw_json"], source, now_str,
                ))
                continue

            raw_json_existing = existing_raw_json.get(gid)
            existing_payload = _json_loads(raw_json_existing) if raw_json_existing else {}
            if not isinstance(existing_payload, dict):
                existing_payload = {}
            merged, added_fields, conflicts = merge_historical_basketball_game_metadata(existing_payload, item)

            for conflict in conflicts:
                field = conflict.get("field")
                if field:
                    conflict_counts[field] = conflict_counts.get(field, 0) + 1

            if not added_fields:
                existing_unchanged += 1
                continue

            values = _basketball_row_values(merged)
            update_rows.append((
                values["game_date"], values["status_short"],
                values["home_team_id"], values["away_team_id"],
                values["home_team"], values["away_team"],
                values["home_points"], values["away_points"],
                values["raw_json"], now_str,
                source, gid,
            ))

        if insert_rows:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO historical_basketball_games (
                            game_id, league_id, season, game_date, status_short,
                            home_team_id, away_team_id, home_team, away_team,
                            home_points, away_points, raw_json, source, fetched_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (source, game_id) DO NOTHING
                        """,
                        insert_rows,
                    )
                    inserted_count += max(int(cur.rowcount or 0), 0)
            else:
                cursor = conn.executemany(
                    """
                    INSERT OR IGNORE INTO historical_basketball_games (
                        game_id, league_id, season, game_date, status_short,
                        home_team_id, away_team_id, home_team, away_team,
                        home_points, away_points, raw_json, source, fetched_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    insert_rows,
                )
                inserted_count += max(int(cursor.rowcount or 0), 0)

        if update_rows:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.executemany(update_sql, update_rows)
            else:
                conn.executemany(update_sql, update_rows)
            enriched_count += len(update_rows)

        conn.commit()

        return {
            "total": len(games),
            "valid": len(valid_games),
            "inserted": inserted_count,
            "enriched": enriched_count,
            "already_existing": existing_unchanged,
            "duplicates_skipped": dup_count,
            "rejected_count": rejected_count,
            "rejection_reasons": rejection_reasons,
            "metadata_conflicts": conflict_counts,
        }

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _with_market_selection(confidence, market_selection):
    """Persist selector evidence alongside the prediction's confidence JSON.

    The selector result is written only for new snapshots; an existing row is
    never modified, and the legacy confidence fields keep their shape.
    """
    if not isinstance(market_selection, dict):
        return confidence
    base = dict(confidence) if isinstance(confidence, dict) else {}
    base["market_selection"] = market_selection
    return base


def save_prediction_snapshot(
    fixture_id,
    prediction_timestamp=None,
    kickoff_at=None,
    sport="football",
    league_id=None,
    season=None,
    canonical_home_id=None,
    canonical_away_id=None,
    home_team=None,
    away_team=None,
    prediction_context="PRE_MATCH",
    model_version=None,
    feature_version=None,
    calibration_version=None,
    data_cutoff_timestamp=None,
    markets=None,
    features=None,
    confidence=None,
    quality_gate=None,
    reason_codes=None,
    odds_comparison=None,
    edge=None,
    ev=None,
    uncertainty_state=None,
    prediction_record=None,
    market_selection=None,
    idempotency_key=None,
    lifecycle_id=None,
    model_inputs=None,
):
    """
    Save an immutable prediction snapshot into prediction_snapshots table.

    Does NOT enforce unique constraint on fixture_id so multiple predictions
    for the same fixture are archived over time.

    When an idempotency key, lifecycle reference or model-input payload is
    supplied, the persisted-cycle path is used: one snapshot per prediction
    cycle, carrying the actual model inputs.
    """
    if idempotency_key is not None or lifecycle_id is not None or model_inputs is not None:
        return save_prediction_snapshot_cycle(dict(locals()))
    fixture_id = _validate_positive_int(fixture_id, "fixture_id")
    now_str = _utc_now()
    if prediction_timestamp is None:
        prediction_timestamp = now_str

    sport = _validate_text(sport or "football", "sport").lower()
    league_id = _validate_optional_positive_int(league_id, "league_id")
    season = _validate_optional_positive_int(season, "season")

    rec = prediction_record if isinstance(prediction_record, dict) else {}

    model_version = model_version or rec.get("model_version") or getattr(config, "MODEL_VERSION", "v3.0.0")
    feature_version = feature_version or rec.get("feature_version") or getattr(config, "FEATURE_VERSION", "v3.0.0")
    calibration_version = calibration_version or rec.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    quality_gate = quality_gate or rec.get("quality_gate") or "PASS"
    reason_codes = reason_codes if reason_codes is not None else rec.get("reason_codes", [])
    edge = edge if edge is not None else rec.get("edge")
    ev = ev if ev is not None else rec.get("ev")
    uncertainty_state = uncertainty_state or (rec.get("uncertainty", {}).get("state") if isinstance(rec.get("uncertainty"), dict) else None)

    markets_data = markets or rec.get("markets") or rec.get("raw_probabilities") or {}
    markets_json_str = _json_dumps(markets_data, "markets")
    features_json_str = _json_dumps(features, "features") if features is not None else (_json_dumps(rec.get("feature_snapshot"), "features") if rec.get("feature_snapshot") else None)
    if market_selection is None and isinstance(rec.get("market_selection"), dict):
        market_selection = rec.get("market_selection")
    confidence = _with_market_selection(
        confidence if confidence is not None else rec.get("confidence"), market_selection
    )
    confidence_json_str = _json_dumps(confidence, "confidence") if confidence is not None else None
    reasons_json_str = _json_dumps(reason_codes, "reason_codes") if reason_codes is not None else None
    odds_json_str = _json_dumps(odds_comparison, "odds_comparison") if odds_comparison is not None else None

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO prediction_snapshots (
                        fixture_id, prediction_timestamp, kickoff_at, sport,
                        league_id, season, canonical_home_id, canonical_away_id,
                        home_team, away_team, prediction_context, model_version,
                        feature_version, calibration_version, data_cutoff_timestamp,
                        markets_json, features_json, confidence_json, quality_gate,
                        reason_codes_json, odds_comparison_json, edge, ev,
                        uncertainty_state, created_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    RETURNING id
                    """,
                    (
                        fixture_id, prediction_timestamp, kickoff_at, sport,
                        league_id, season, canonical_home_id, canonical_away_id,
                        home_team, away_team, prediction_context, model_version,
                        feature_version, calibration_version, data_cutoff_timestamp,
                        markets_json_str, features_json_str, confidence_json_str, quality_gate,
                        reasons_json_str, odds_json_str, edge, ev,
                        uncertainty_state, now_str,
                    ),
                )
                row = cur.fetchone()
                snapshot_id = row[0] if row else None
            conn.commit()
        else:
            cursor = conn.execute(
                """
                INSERT INTO prediction_snapshots (
                    fixture_id, prediction_timestamp, kickoff_at, sport,
                    league_id, season, canonical_home_id, canonical_away_id,
                    home_team, away_team, prediction_context, model_version,
                    feature_version, calibration_version, data_cutoff_timestamp,
                    markets_json, features_json, confidence_json, quality_gate,
                    reason_codes_json, odds_comparison_json, edge, ev,
                    uncertainty_state, created_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    fixture_id, prediction_timestamp, kickoff_at, sport,
                    league_id, season, canonical_home_id, canonical_away_id,
                    home_team, away_team, prediction_context, model_version,
                    feature_version, calibration_version, data_cutoff_timestamp,
                    markets_json_str, features_json_str, confidence_json_str, quality_gate,
                    reasons_json_str, odds_json_str, edge, ev,
                    uncertainty_state, now_str,
                ),
            )
            snapshot_id = cursor.lastrowid
            conn.commit()

        return snapshot_id

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_SNAPSHOT_CYCLE_COLUMNS = ("idempotency_key", "lifecycle_id", "model_inputs_json")


def _prediction_snapshot_cycle_columns(conn, db_type):
    """Cycle columns actually present on ``prediction_snapshots``.

    They are added by ``lifecycle_storage.ensure_schema()``, so an older
    database (or a snapshot written before the lifecycle existed) can still be
    read without assuming them.
    """
    if db_type == "postgres":
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'prediction_snapshots'
                  AND column_name = ANY(%s)
                """,
                (list(_SNAPSHOT_CYCLE_COLUMNS),),
            )
            present = {row[0] for row in cur.fetchall()}
    else:
        present = {
            row[1] for row in conn.execute("PRAGMA table_info(prediction_snapshots)").fetchall()
        } & set(_SNAPSHOT_CYCLE_COLUMNS)
    return [column for column in _SNAPSHOT_CYCLE_COLUMNS if column in present]


def get_prediction_snapshots(fixture_id=None, sport=None, limit=100):
    """
    Retrieve prediction snapshots (read-only, newest first).

    Allows filtering by fixture_id and/or sport. The persisted cycle identity
    (idempotency key and lifecycle link) and the exact model inputs supplied to
    the model are returned when the stored schema carries them.
    """
    limit = _validate_positive_int(limit, "limit")
    fixture_id = _validate_optional_positive_int(fixture_id, "fixture_id")
    if sport is not None:
        sport = _validate_text(sport, "sport").lower()

    where_clauses = []
    params = []

    if fixture_id is not None:
        where_clauses.append("fixture_id = %s")
        params.append(fixture_id)

    if sport is not None:
        where_clauses.append("sport = %s")
        params.append(sport)

    where_str = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    conn, db_type = _connect()

    try:
        cycle_columns = _prediction_snapshot_cycle_columns(conn, db_type)
        extra_sql = "".join(f", {column}" for column in cycle_columns)

        if db_type == "postgres":
            query = f"""
                SELECT id, fixture_id, prediction_timestamp, kickoff_at, sport,
                       league_id, season, canonical_home_id, canonical_away_id,
                       home_team, away_team, prediction_context, model_version,
                       feature_version, calibration_version, data_cutoff_timestamp,
                       markets_json, features_json, confidence_json, quality_gate,
                       reason_codes_json, odds_comparison_json, edge, ev,
                       uncertainty_state, created_at{extra_sql}
                FROM prediction_snapshots
                {where_str}
                ORDER BY prediction_timestamp DESC, id DESC
                LIMIT %s
            """
            with conn.cursor() as cur:
                cur.execute(query, params + [limit])
                rows = cur.fetchall()
        else:
            q_sqlite = where_str.replace("%s", "?")
            query = f"""
                SELECT id, fixture_id, prediction_timestamp, kickoff_at, sport,
                       league_id, season, canonical_home_id, canonical_away_id,
                       home_team, away_team, prediction_context, model_version,
                       feature_version, calibration_version, data_cutoff_timestamp,
                       markets_json, features_json, confidence_json, quality_gate,
                       reason_codes_json, odds_comparison_json, edge, ev,
                       uncertainty_state, created_at{extra_sql}
                FROM prediction_snapshots
                {q_sqlite}
                ORDER BY prediction_timestamp DESC, id DESC
                LIMIT ?
            """
            rows = conn.execute(query, params + [limit]).fetchall()

        snapshots = []
        for row in rows:
            snapshot = {
                "id": row[0],
                "fixture_id": row[1],
                "prediction_timestamp": row[2],
                "kickoff_at": row[3],
                "sport": row[4],
                "league_id": row[5],
                "season": row[6],
                "canonical_home_id": row[7],
                "canonical_away_id": row[8],
                "home_team": row[9],
                "away_team": row[10],
                "prediction_context": row[11],
                "model_version": row[12],
                "feature_version": row[13],
                "calibration_version": row[14],
                "data_cutoff_timestamp": row[15],
                "markets": _json_loads(row[16]),
                "features": _json_loads(row[17]),
                "confidence": _json_loads(row[18]),
                "quality_gate": row[19],
                "reason_codes": _json_loads(row[20]),
                "odds_comparison": _json_loads(row[21]),
                "edge": row[22],
                "ev": row[23],
                "uncertainty_state": row[24],
                "created_at": row[25],
            }
            # Cycle identity and the exact model inputs, when the stored row has
            # them: retrieval never reconstructs or approximates model inputs.
            for offset, column in enumerate(cycle_columns):
                value = row[26 + offset]
                snapshot["model_inputs" if column == "model_inputs_json" else column] = (
                    _json_loads(value) if column == "model_inputs_json" else value
                )
            snapshots.append(snapshot)

        return snapshots

    finally:
        conn.close()


def get_historical_basketball_games(league_id, season, source=None, include_storage_source=False):
    """
    Retrieve stored historical basketball games for a league and season.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if source is not None:
                    cur.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = %s AND season = %s AND source = %s
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season, source),
                    )
                else:
                    cur.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = %s AND season = %s
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season),
                    )
                rows = cur.fetchall()
        else:
            try:
                if source is not None:
                    rows = conn.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = ? AND season = ? AND source = ?
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season, source),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = ? AND season = ?
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season),
                    ).fetchall()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                if source is not None:
                    rows = conn.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = ? AND season = ? AND source = ?
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season, source),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT raw_json, source
                        FROM historical_basketball_games
                        WHERE league_id = ? AND season = ?
                        ORDER BY game_date ASC, game_id ASC
                        """,
                        (league_id, season),
                    ).fetchall()

        games = []
        for row in rows:
            payload = _json_loads(row[0])
            if isinstance(payload, dict):
                if include_storage_source:
                    payload["_storage_source"] = row[1]
                games.append(payload)

        return games

    finally:
        conn.close()


def get_historical_basketball_game_count(league_id, season):
    """Get count of stored historical basketball games for a league and season."""
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM historical_basketball_games WHERE league_id = %s AND season = %s",
                    (league_id, season),
                )
                row = cur.fetchone()
                return row[0] if row else 0
        else:
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM historical_basketball_games WHERE league_id = ? AND season = ?",
                    (league_id, season),
                ).fetchone()
                return row[0] if row else 0
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                row = conn.execute(
                    "SELECT COUNT(*) FROM historical_basketball_games WHERE league_id = ? AND season = ?",
                    (league_id, season),
                ).fetchone()
                return row[0] if row else 0
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Backtest Persistence Storage Functions
# ----------------------------------------------------------------------


def save_backtest_run(run_data, market_metrics=None):
    """
    Save a completed backtest experiment run and its structured market metrics.
    """
    if not isinstance(run_data, dict):
        raise ValueError("run_data must be a dictionary.")

    run_id = _validate_text(run_data.get("run_id"), "run_id")
    sport = _validate_text(run_data.get("sport", "football"), "sport").lower()
    league_id = _validate_positive_int(run_data.get("league_id"), "league_id")
    season = _validate_positive_int(run_data.get("season"), "season")
    dataset_identity = run_data.get("dataset_identity") or f"{sport}_{league_id}_{season}"
    model_version = run_data.get("model_version") or getattr(config, "MODEL_VERSION", "v3.0.0")
    feature_version = run_data.get("feature_version") or getattr(config, "FEATURE_VERSION", "v3.0.0")
    calibration_version = run_data.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    dataset_fixture_count = _validate_non_negative_int(run_data.get("dataset_fixture_count", 0), "dataset_fixture_count")
    sample_size = _validate_positive_int(run_data.get("sample_size", 1), "sample_size")
    min_prior_matches = _validate_non_negative_int(run_data.get("min_prior_matches", 0), "min_prior_matches")
    sample_seed = run_data.get("sample_seed")
    selected_count = _validate_non_negative_int(run_data.get("selected_count", 0), "selected_count")
    graded_count = _validate_non_negative_int(run_data.get("graded_count", 0), "graded_count")
    accuracy = run_data.get("accuracy")
    brier_score = run_data.get("brier_score")
    log_loss = run_data.get("log_loss")
    ece = run_data.get("ece")
    enrichment_status = run_data.get("enrichment_status", "NONE")
    started_at = run_data.get("started_at") or _utc_now()
    completed_at = run_data.get("completed_at") or _utc_now()
    eval_json_str = _json_dumps(run_data.get("evaluation_json"), "evaluation_json") if run_data.get("evaluation_json") else None
    code_version = run_data.get("code_version")
    season_start = run_data.get("season_start")
    season_end = run_data.get("season_end")
    evaluation_mode = run_data.get("evaluation_mode", "rolling_window")
    fixture_selection = run_data.get("fixture_selection", "completed_fixtures")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO backtest_runs (
                            run_id, sport, league_id, season, dataset_identity,
                            model_version, feature_version, calibration_version,
                            dataset_fixture_count, sample_size, min_prior_matches, sample_seed,
                            selected_count, graded_count, accuracy, brier_score, log_loss, ece,
                            enrichment_status, started_at, completed_at, evaluation_json, code_version,
                            season_start, season_end, evaluation_mode, fixture_selection
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (run_id) DO UPDATE SET
                            accuracy = EXCLUDED.accuracy,
                            brier_score = EXCLUDED.brier_score,
                            log_loss = EXCLUDED.log_loss,
                            ece = EXCLUDED.ece,
                            model_version = EXCLUDED.model_version,
                            feature_version = EXCLUDED.feature_version,
                            calibration_version = EXCLUDED.calibration_version,
                            evaluation_json = EXCLUDED.evaluation_json,
                            completed_at = EXCLUDED.completed_at,
                            season_start = EXCLUDED.season_start,
                            season_end = EXCLUDED.season_end,
                            evaluation_mode = EXCLUDED.evaluation_mode,
                            fixture_selection = EXCLUDED.fixture_selection
                        """,
                        (
                            run_id, sport, league_id, season, dataset_identity,
                            model_version, feature_version, calibration_version,
                            dataset_fixture_count, sample_size, min_prior_matches, sample_seed,
                            selected_count, graded_count, accuracy, brier_score, log_loss, ece,
                            enrichment_status, started_at, completed_at, eval_json_str, code_version,
                            season_start, season_end, evaluation_mode, fixture_selection,
                        ),
                    )

                    if isinstance(market_metrics, (list, tuple)):
                        for mm in market_metrics:
                            if not isinstance(mm, dict):
                                continue
                            m_key = mm.get("market_key", "unknown")
                            s_count = mm.get("sample_count", 0)
                            acc = mm.get("accuracy")
                            brier = mm.get("brier_score")
                            lloss = mm.get("log_loss")
                            m_ece = mm.get("ece")
                            m_json_str = _json_dumps(mm.get("metrics_json"), "metrics_json") if mm.get("metrics_json") else None

                            cur.execute(
                                """
                                INSERT INTO backtest_market_metrics (
                                    run_id, sport, market_key, sample_count, accuracy, brier_score, log_loss, ece, metrics_json
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (run_id, sport, m_key, s_count, acc, brier, lloss, m_ece, m_json_str),
                            )

        else:
            conn.execute(
                """
                INSERT INTO backtest_runs (
                    run_id, sport, league_id, season, dataset_identity,
                    model_version, feature_version, calibration_version,
                    dataset_fixture_count, sample_size, min_prior_matches, sample_seed,
                    selected_count, graded_count, accuracy, brier_score, log_loss, ece,
                    enrichment_status, started_at, completed_at, evaluation_json, code_version,
                    season_start, season_end, evaluation_mode, fixture_selection
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id) DO UPDATE SET
                    accuracy = excluded.accuracy,
                    brier_score = excluded.brier_score,
                    log_loss = excluded.log_loss,
                    ece = excluded.ece,
                    model_version = excluded.model_version,
                    feature_version = excluded.feature_version,
                    calibration_version = excluded.calibration_version,
                    evaluation_json = excluded.evaluation_json,
                    completed_at = excluded.completed_at,
                    season_start = excluded.season_start,
                    season_end = excluded.season_end,
                    evaluation_mode = excluded.evaluation_mode,
                    fixture_selection = excluded.fixture_selection
                """,
                (
                    run_id, sport, league_id, season, dataset_identity,
                    model_version, feature_version, calibration_version,
                    dataset_fixture_count, sample_size, min_prior_matches, sample_seed,
                    selected_count, graded_count, accuracy, brier_score, log_loss, ece,
                    enrichment_status, started_at, completed_at, eval_json_str, code_version,
                    season_start, season_end, evaluation_mode, fixture_selection,
                ),
            )

            if isinstance(market_metrics, (list, tuple)):
                for mm in market_metrics:
                    if not isinstance(mm, dict):
                        continue
                    m_key = mm.get("market_key", "unknown")
                    s_count = mm.get("sample_count", 0)
                    acc = mm.get("accuracy")
                    brier = mm.get("brier_score")
                    lloss = mm.get("log_loss")
                    m_ece = mm.get("ece")
                    m_json_str = _json_dumps(mm.get("metrics_json"), "metrics_json") if mm.get("metrics_json") else None

                    conn.execute(
                        """
                        INSERT INTO backtest_market_metrics (
                            run_id, sport, market_key, sample_count, accuracy, brier_score, log_loss, ece, metrics_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (run_id, sport, m_key, s_count, acc, brier, lloss, m_ece, m_json_str),
                    )

            conn.commit()

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_latest_backtest_runs(sport=None, limit=10):
    """
    Fetch recent backtest experiment runs for summary dashboard/reporting.
    """
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if sport:
                    cur.execute(
                        """
                        SELECT run_id, sport, league_id, season, dataset_fixture_count, sample_size,
                               graded_count, accuracy, brier_score, log_loss, completed_at
                        FROM backtest_runs
                        WHERE sport = %s
                        ORDER BY completed_at DESC
                        LIMIT %s
                        """,
                        (sport.lower(), limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT run_id, sport, league_id, season, dataset_fixture_count, sample_size,
                               graded_count, accuracy, brier_score, log_loss, completed_at
                        FROM backtest_runs
                        ORDER BY completed_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                return cur.fetchall()
        else:
            if sport:
                return conn.execute(
                    """
                    SELECT run_id, sport, league_id, season, dataset_fixture_count, sample_size,
                           graded_count, accuracy, brier_score, log_loss, completed_at
                    FROM backtest_runs
                    WHERE sport = ?
                    ORDER BY completed_at DESC
                    LIMIT ?
                    """,
                    (sport.lower(), limit),
                ).fetchall()
            else:
                return conn.execute(
                    """
                    SELECT run_id, sport, league_id, season, dataset_fixture_count, sample_size,
                           graded_count, accuracy, brier_score, log_loss, completed_at
                    FROM backtest_runs
                    ORDER BY completed_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
    except Exception:
        return []
    finally:
        conn.close()


def get_all_historical_datasets():
    """
    Retrieve status for all historical datasets stored in Neon / local DB.
    Returns list of dicts ordered by sport, league_id, season DESC.
    """
    conn, db_type = _connect()
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT sport, league_id, season, status, fixture_count, expected_pages,
                           pages_completed, acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, error_reason
                    FROM historical_datasets
                    ORDER BY sport ASC, league_id ASC, season DESC
                    """
                )
                rows = cur.fetchall()
        else:
            try:
                rows = conn.execute(
                    """
                    SELECT sport, league_id, season, status, fixture_count, expected_pages,
                           pages_completed, acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, error_reason
                    FROM historical_datasets
                    ORDER BY sport ASC, league_id ASC, season DESC
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                rows = conn.execute(
                    """
                    SELECT sport, league_id, season, status, fixture_count, expected_pages,
                           pages_completed, acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, error_reason
                    FROM historical_datasets
                    ORDER BY sport ASC, league_id ASC, season DESC
                    """
                ).fetchall()

        results = []
        for r in rows:
            results.append({
                "sport": r[0],
                "league_id": r[1],
                "season": r[2],
                "status": r[3],
                "fixture_count": r[4],
                "expected_pages": r[5] or 0,
                "pages_completed": r[6] or 0,
                "acquisition_complete": bool(r[7]),
                "enrichment_status": r[8] or "NONE",
                "rejected_count": r[9] or 0,
                "empty_pages_count": r[10] or 0,
                "completed_at": r[11],
                "updated_at": r[12],
                "error_reason": r[13],
            })
        return results
    finally:
        conn.close()


def _is_missing_schema_error(exc):
    text = str(exc).lower()
    if psycopg is not None:
        try:
            if isinstance(exc, (psycopg.errors.UndefinedColumn, psycopg.errors.UndefinedTable)):
                return True
        except (AttributeError, TypeError):
            pass
    return "does not exist" in text or "undefinedcolumn" in text or "undefinedtable" in text or "no such column" in text or "no such table" in text


_MANIFEST_SCHEMA_READY = False


def _ensure_manifest_schema_ready():
    """Initialize the manifest schema once per process before a status read."""
    global _MANIFEST_SCHEMA_READY
    if _MANIFEST_SCHEMA_READY:
        return
    try:
        init_db()
        _MANIFEST_SCHEMA_READY = True
    except Exception:
        pass


def get_historical_dataset_status(league_id, season, sport="football"):
    """
    Get the dataset manifest status for a sport, league, and season.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")
    sport = _validate_text(sport, "sport").lower()

    _ensure_manifest_schema_ready()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, fixture_count, expected_pages, pages_completed,
                           acquisition_complete, enrichment_status, rejected_count, empty_pages_count,
                           completed_at, updated_at, error_reason, expected_team_ids_json,
                           coverage_unit, provider_coverage_json
                    FROM historical_datasets
                    WHERE sport = %s AND league_id = %s AND season = %s
                    """,
                    (sport, league_id, season),
                )
                row = cur.fetchone()
        else:
            try:
                row = conn.execute(
                    """
                    SELECT status, fixture_count, expected_pages, pages_completed,
                           acquisition_complete, enrichment_status, rejected_count, empty_pages_count,
                           completed_at, updated_at, error_reason, expected_team_ids_json,
                           coverage_unit, provider_coverage_json
                    FROM historical_datasets
                    WHERE sport = ? AND league_id = ? AND season = ?
                    """,
                    (sport, league_id, season),
                ).fetchone()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                row = conn.execute(
                    """
                    SELECT status, fixture_count, expected_pages, pages_completed,
                           acquisition_complete, enrichment_status, rejected_count, empty_pages_count,
                           completed_at, updated_at, error_reason, expected_team_ids_json,
                           coverage_unit, provider_coverage_json
                    FROM historical_datasets
                    WHERE sport = ? AND league_id = ? AND season = ?
                    """,
                    (sport, league_id, season),
                ).fetchone()

        if row:
            raw_provider_coverage = row[13] if len(row) > 13 else None
            if isinstance(raw_provider_coverage, dict):
                provider_coverage = raw_provider_coverage
            else:
                provider_coverage = _json_loads(raw_provider_coverage) if raw_provider_coverage else None

            return {
                "sport": sport,
                "league_id": league_id,
                "season": season,
                "status": row[0],
                "fixture_count": row[1],
                "expected_pages": row[2] or 0,
                "pages_completed": row[3] or 0,
                "acquisition_complete": bool(row[4]),
                "enrichment_status": row[5] or "NONE",
                "rejected_count": row[6] or 0,
                "empty_pages_count": row[7] or 0,
                "completed_at": row[8],
                "updated_at": row[9],
                "error_reason": row[10],
                "expected_team_ids": _json_loads(row[11]) if len(row) > 11 else None,
                "coverage_unit": (row[12] if len(row) > 12 and row[12] else "pages"),
                "provider_coverage": provider_coverage,
            }

        return {
            "sport": sport,
            "league_id": league_id,
            "season": season,
            "status": "INCOMPLETE",
            "fixture_count": 0,
            "expected_pages": 0,
            "pages_completed": 0,
            "acquisition_complete": False,
            "enrichment_status": "NONE",
            "rejected_count": 0,
            "empty_pages_count": 0,
            "completed_at": None,
            "updated_at": None,
            "error_reason": None,
            "coverage_unit": "pages",
            "provider_coverage": None,
        }

    finally:
        conn.close()


def list_historical_datasets(sport=None):
    """List persisted historical dataset manifests in stable order (read-only)."""
    _ensure_manifest_schema_ready()
    sport_filter = _validate_text(sport, "sport").lower() if sport else None
    conn, db_type = _connect()
    try:
        where = ""
        params = ()
        if sport_filter:
            where = " WHERE sport = %s" if db_type == "postgres" else " WHERE sport = ?"
            params = (sport_filter,)
        sql = (
            "SELECT sport, league_id, season, status, fixture_count, expected_pages, "
            "pages_completed, acquisition_complete, enrichment_status, rejected_count, "
            "empty_pages_count, completed_at, updated_at, source, error_reason, "
            "expected_team_ids_json, coverage_unit, provider_coverage_json "
            "FROM historical_datasets" + where + " ORDER BY sport, league_id, season"
        )
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall() or []
        else:
            rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    manifests = []
    for row in rows:
        coverage = row[17]
        if not isinstance(coverage, dict):
            coverage = _json_loads(coverage) if coverage else None
        teams = row[15]
        if not isinstance(teams, (list, dict)):
            teams = _json_loads(teams) if teams else None
        manifests.append({
            "sport": row[0], "league_id": row[1], "season": row[2], "status": row[3],
            "fixture_count": row[4], "expected_pages": row[5] or 0,
            "pages_completed": row[6] or 0, "acquisition_complete": bool(row[7]),
            "enrichment_status": row[8] or "NONE", "rejected_count": row[9] or 0,
            "empty_pages_count": row[10] or 0, "completed_at": row[11],
            "updated_at": row[12], "source": row[13], "error_reason": row[14],
            "expected_team_ids": teams, "coverage_unit": row[16] or "pages",
            "provider_coverage": coverage,
        })
    return manifests


def _approved_historical_sources(sport):
    """
    Return the source cohort a football manifest may describe.

    Football historical completion, attribution and persisted-evidence validation
    cover only the approved acquisition cohort. Legacy `api_football`,
    `football_data_org` and umbrella `soccerdata` rows stay physically present but
    can never satisfy, inflate or invalidate an approved dataset. Basketball has a
    single writer contract, so it keeps its existing all-source behavior (`None`).
    """
    if str(sport or "").strip().lower() != "football":
        return None
    return tuple(getattr(config, "FOOTBALL_APPROVED_HISTORICAL_SOURCES", ()) or ())


def _persisted_historical_record_count(sport, league_id, season):
    """
    Return the record count a dataset's manifest must describe.

    For football this is the approved historical acquisition cohort, so a legacy
    row can neither make an approved manifest look inconsistent nor let a caller
    promote a dataset on records the approved contract never acquired.
    """
    if sport == "basketball":
        return get_historical_basketball_game_count(league_id, season)
    return get_historical_fixture_count(
        league_id, season, sources=_approved_historical_sources(sport)
    )


def _persisted_historical_records(sport, league_id, season):
    """
    Return the persisted records that justify a dataset's state.

    The database remains the source of truth, but for football the approved
    acquisition cohort is the only evidence a manifest may describe: legacy rows
    stay physically present and are never validated, merged or counted here.
    """
    if sport == "basketball":
        return get_historical_basketball_games(league_id, season, include_storage_source=True)
    return get_historical_fixtures(
        league_id,
        season,
        include_reconciliation_candidates=True,
        sources=_approved_historical_sources(sport),
    )


def derive_manifest_source(sport, league_id, season):
    """
    Derive a dataset's manifest source from the records actually persisted.

    The manifest must describe the data it covers. A caller that omits `source`
    therefore gets the persisted provider(s) -- a single provider name, or 'mixed'
    when several providers contributed -- instead of a legacy default constant that
    could label ESPN-written NBA records as API-Basketball. Returns None when the
    dataset holds no attributable records, so the caller never invents a provider.
    """
    records = _persisted_historical_records(sport, league_id, season)
    sources = set()
    for record in records if isinstance(records, list) else []:
        if isinstance(record, dict):
            sources.update(_record_provider_names(record))
    for label in ("mixed", "reconciled", "internal_db", "none", "unknown"):
        sources.discard(label)
    if not sources:
        return None
    if len(sources) == 1:
        return next(iter(sources))
    return "mixed"


def _record_provider_names(record):
    """Return every provider that contributed to one persisted record.

    The original owner, the writer label, enrichment providers and reconciled
    field provenance all describe contribution. Attempted-but-empty providers are
    absent by construction, so this never turns a failed attempt into attribution.
    """
    names = set()

    def _add(value):
        if isinstance(value, str) and value.strip():
            names.add(value.strip())

    _add(record.get("_storage_source"))
    _add(record.get("source"))

    provenance = record.get("provider_provenance")
    if isinstance(provenance, dict):
        _add(provenance.get("provider"))
        for value in provenance.get("providers") or []:
            _add(value)

    native_ids = record.get("provider_fixture_ids")
    if isinstance(native_ids, dict):
        for value in native_ids:
            _add(value)

    field_provenance = record.get("field_provenance")
    if isinstance(field_provenance, dict):
        for value in field_provenance.values():
            _add(value)

    reconciliation = record.get("reconciliation_metadata")
    if isinstance(reconciliation, dict):
        for value in reconciliation.get("providers_used") or []:
            _add(value)

    return names


def _verified_empty_coverage_units(provider_coverage):
    """
    Count the coverage units an approved provider independently recorded as a
    legitimate no-games period (for example an NBA month whose request succeeded
    and returned zero events).

    An empty period is only accepted when the provider evidence says so; an empty
    response on its own is never treated as proof of completion.
    """
    total = 0
    if isinstance(provider_coverage, dict):
        for entry in provider_coverage.values():
            if isinstance(entry, dict):
                value = entry.get("valid_empty_units")
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    total += value
    return total


def _has_validated_provider_coverage(provider_coverage):
    """
    True when the recorded provider coverage contains at least one provider whose
    acquisition completed with a VALIDATED outcome.
    """
    if not isinstance(provider_coverage, dict) or not provider_coverage:
        return False
    if provider_coverage.get("status") == "VALIDATED":
        return True
    for entry in provider_coverage.values():
        if isinstance(entry, dict) and entry.get("status") == "VALIDATED":
            return True
    return False


def _validate_persisted_completion_evidence(
    sport,
    league_id,
    season,
    expected_team_ids=None,
    provider_coverage=None,
    expected_pages=None,
    pages_completed=None,
    rejected_count=None,
    empty_pages_count=None,
    coverage_unit=None,
):
    """
    Independently validate a persisted dataset before it may be marked COMPLETE.

    Returns (is_valid, reason). The database is the source of truth: every
    persisted record is re-validated here, duplicate source-scoped identities are
    rejected, and the caller's provider coverage must be internally consistent and
    supported by a validated provider. Caller-supplied counts are never accepted
    in place of persisted facts. For football the validated evidence is the
    approved historical cohort, so legacy rows can neither pass nor fail an
    approved dataset's validation.
    """
    records = _persisted_historical_records(sport, league_id, season)
    if not isinstance(records, list) or not records:
        return False, "no_persisted_records"

    if sport == "basketball":
        import historical_sync

        evidence = {
            "fixture_count": len(records),
            "expected_pages": expected_pages,
            "pages_completed": pages_completed,
            "rejected_count": rejected_count,
            "empty_pages_count": empty_pages_count,
            "coverage_unit": coverage_unit,
            "provider_coverage": provider_coverage,
        }
        if not historical_sync._validate_historical_basketball_dataset(
            records, league_id, season, evidence
        ):
            return False, "persisted_basketball_dataset_invalid"
        return True, "basketball_records_validated"

    seen_identities = set()
    for record in records:
        is_valid, reason, _ = validate_historical_fixture(
            record,
            target_league_id=league_id,
            target_season=season,
            require_completed=True,
        )
        if not is_valid:
            return False, f"invalid_persisted_fixture_{reason}"

        fixture_obj = record.get("fixture") if isinstance(record.get("fixture"), dict) else {}
        fixture_id = _parse_strict_int(fixture_obj.get("id"))
        record_source = record.get("source")
        if not record_source and isinstance(record.get("provider_provenance"), dict):
            record_source = record["provider_provenance"].get("provider")
        identity = (str(record_source or ""), fixture_id)
        if identity in seen_identities:
            return False, "duplicate_persisted_fixture_identity"
        seen_identities.add(identity)

    if expected_team_ids:
        import data_resolver

        canonical_ids = data_resolver._validate_and_canonicalize_team_manifest(
            expected_team_ids, league_id, sport=sport
        )
        if not canonical_ids:
            return False, "expected_team_universe_invalid"

    return True, "football_records_validated"


def mark_historical_dataset_complete(
    league_id,
    season,
    fixture_count,
    source=None,
    sport="football",
    expected_pages=1,
    pages_completed=1,
    acquisition_complete=True,
    enrichment_status="NONE",
    rejected_count=0,
    empty_pages_count=0,
    expected_team_ids=None,
    coverage_unit="pages",
    provider_coverage=None,
):
    """
    Mark a historical dataset as COMPLETE.

    Storage-level completion invariants enforced (all of them must hold):
    - The persisted dataset exists and the supplied `fixture_count` equals the
      persisted record count; the database is the source of truth, so a caller can
      never promote a dataset with a fabricated or stale count. For football that
      count is the approved historical acquisition cohort, so legacy rows can
      neither satisfy nor inflate an approved dataset's completion.
    - Every persisted record independently passes the sport-specific validation
      (canonical team identities, valid kickoff, completed status, valid scores,
      unique source-scoped identities).
    - expected_pages > 0, pages_completed == expected_pages and
      acquisition_complete is True.
    - rejected_count == 0.
    - empty_pages_count does not exceed the coverage units that an approved
      provider independently recorded as a legitimate no-games period; an empty
      response is never assumed to be a legitimate empty period.
    - At least one provider completed with a VALIDATED outcome.
    - The competition lifecycle is independently COMPLETED. Acquisition state and
      competition lifecycle are separate concepts, so an ongoing, upcoming or
      unverifiable season can never be marked COMPLETE.
    - After the write, the persisted manifest is re-read and reconciled against the
      persisted records; a mismatch reverts the dataset to INCOMPLETE so the
      manifest and the records can never contradict each other.

    The same invariant is used by fresh acquisition, resumed acquisition and
    read-only revalidation; there is no path that accepts what another path
    rejects.

    `expected_pages`/`pages_completed` are generic acquisition coverage units;
    `coverage_unit` names the unit actually used (for example 'api_pages',
    'espn_months' or 'single_shot') so provider-specific progress is never
    misrepresented. `provider_coverage` records the per-provider breakdown.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")
    fixture_count = _validate_non_negative_int(fixture_count, "fixture_count")
    rejected_count = _validate_non_negative_int(rejected_count, "rejected_count")
    empty_pages_count = _validate_non_negative_int(empty_pages_count, "empty_pages_count")
    sport = _validate_text(sport, "sport").lower()
    coverage_unit = _validate_text(coverage_unit, "coverage_unit").lower() if coverage_unit else "pages"
    # The manifest source describes the records actually persisted. A caller that
    # omits `source` never gets a legacy provider constant that could contradict
    # the data (for example ESPN-written NBA rows labelled api_basketball).
    if source is None:
        source = derive_manifest_source(sport, league_id, season) or "unknown"

    # Storage-level invariant enforcement
    if fixture_count <= 0:
        raise ValueError("Cannot mark dataset COMPLETE when fixture_count is 0.")
    if expected_pages <= 0:
        raise ValueError(f"Cannot mark dataset COMPLETE when expected_pages ({expected_pages}) <= 0.")
    if pages_completed != expected_pages:
        raise ValueError(f"Cannot mark dataset COMPLETE when pages_completed ({pages_completed}) != expected_pages ({expected_pages}).")
    if not acquisition_complete:
        raise ValueError("Cannot mark dataset COMPLETE when acquisition_complete is False.")
    if rejected_count > 0:
        raise ValueError(f"Cannot mark dataset COMPLETE when rejected_count ({rejected_count}) > 0.")

    # Empty coverage units are accepted only when an approved provider recorded
    # them as a legitimate no-games period. This is a caller-supplied-consistency
    # check, so it is evaluated before the persisted-data reconciliation below.
    verified_empty_units = _verified_empty_coverage_units(provider_coverage)
    if empty_pages_count > verified_empty_units:
        raise ValueError(
            f"Cannot mark dataset COMPLETE when empty_pages_count ({empty_pages_count}) exceeds the "
            f"independently verified empty coverage units ({verified_empty_units})."
        )

    # Persisted-data reconciliation: the manifest describes what the database
    # holds for this sport/league/season in the cohort the contract covers (the
    # approved historical acquisition sources for football, all sources for
    # basketball).
    persisted_count = _persisted_historical_record_count(sport, league_id, season)
    if persisted_count <= 0:
        raise ValueError(
            f"Cannot mark dataset COMPLETE: no persisted records for sport={sport}, "
            f"league_id={league_id}, season={season} in the approved historical cohort."
        )
    if fixture_count != persisted_count:
        raise ValueError(
            f"Cannot mark dataset COMPLETE: reported fixture_count ({fixture_count}) does not "
            f"match the {persisted_count} persisted record(s)."
        )

    evidence_valid, evidence_reason = _validate_persisted_completion_evidence(
        sport,
        league_id,
        season,
        expected_team_ids=expected_team_ids,
        provider_coverage=provider_coverage,
        expected_pages=expected_pages,
        pages_completed=pages_completed,
        rejected_count=rejected_count,
        empty_pages_count=empty_pages_count,
        coverage_unit=coverage_unit,
    )
    if not evidence_valid:
        raise ValueError(
            f"Cannot mark dataset COMPLETE: the persisted dataset failed validation ({evidence_reason})."
        )

    # Empty coverage units were already reconciled against the provider's
    # verified empty periods above.
    if not _has_validated_provider_coverage(provider_coverage):
        raise ValueError(
            "Cannot mark dataset COMPLETE without at least one provider whose acquisition "
            "completed with a VALIDATED outcome."
        )

    # Competition lifecycle is decided independently of acquisition state. The
    # coverage evidence passed here is justified by the persisted-record and
    # provider-coverage validation performed above, not by the caller's assertion.
    import historical_sync

    lifecycle_coverage = {
        "verified": True,
        "reason": None,
        "coverage_unit": coverage_unit,
        "expected_coverage_units": expected_pages,
        "completed_coverage_units": pages_completed,
        "provider_coverage": provider_coverage,
    }
    lifecycle_state, lifecycle_reason, _ = historical_sync.get_competition_lifecycle(
        sport,
        league_id,
        season,
        _persisted_historical_records(sport, league_id, season),
        coverage=lifecycle_coverage,
    )
    if lifecycle_state != historical_sync.COMPETITION_LIFECYCLE_COMPLETED:
        raise ValueError(
            f"Cannot mark dataset COMPLETE: the competition lifecycle is {lifecycle_state} "
            f"({lifecycle_reason})."
        )

    acq_int = 1 if acquisition_complete else 0
    now_str = _utc_now()
    exp_team_ids_json = _json_dumps(expected_team_ids, "expected_team_ids") if expected_team_ids is not None else None
    provider_coverage_json = _json_dumps(provider_coverage, "provider_coverage") if provider_coverage is not None else None
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO historical_datasets (
                        sport, league_id, season, status, fixture_count, expected_pages, pages_completed,
                        acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, source, error_reason, expected_team_ids_json, coverage_unit, provider_coverage_json
                    )
                    VALUES (%s, %s, %s, 'COMPLETE', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s)
                    ON CONFLICT (sport, league_id, season) DO UPDATE SET
                        status = 'COMPLETE',
                        fixture_count = EXCLUDED.fixture_count,
                        expected_pages = EXCLUDED.expected_pages,
                        pages_completed = EXCLUDED.pages_completed,
                        acquisition_complete = EXCLUDED.acquisition_complete,
                        enrichment_status = EXCLUDED.enrichment_status,
                        rejected_count = EXCLUDED.rejected_count,
                        empty_pages_count = EXCLUDED.empty_pages_count,
                        completed_at = EXCLUDED.completed_at,
                        updated_at = EXCLUDED.updated_at,
                        source = EXCLUDED.source,
                        error_reason = NULL,
                        expected_team_ids_json = COALESCE(EXCLUDED.expected_team_ids_json, historical_datasets.expected_team_ids_json),
                        coverage_unit = EXCLUDED.coverage_unit,
                        provider_coverage_json = COALESCE(EXCLUDED.provider_coverage_json, historical_datasets.provider_coverage_json)
                    """,
                    (
                        sport, league_id, season, fixture_count, expected_pages, pages_completed,
                        acq_int, enrichment_status, rejected_count, empty_pages_count, now_str, now_str, source, exp_team_ids_json,
                        coverage_unit, provider_coverage_json,
                    ),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO historical_datasets (
                    sport, league_id, season, status, fixture_count, expected_pages, pages_completed,
                    acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, source, error_reason, expected_team_ids_json, coverage_unit, provider_coverage_json
                )
                VALUES (?, ?, ?, 'COMPLETE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                ON CONFLICT (sport, league_id, season) DO UPDATE SET
                    status = 'COMPLETE',
                    fixture_count = excluded.fixture_count,
                    expected_pages = excluded.expected_pages,
                    pages_completed = excluded.pages_completed,
                    acquisition_complete = excluded.acquisition_complete,
                    enrichment_status = excluded.enrichment_status,
                    rejected_count = excluded.rejected_count,
                    empty_pages_count = excluded.empty_pages_count,
                    completed_at = excluded.completed_at,
                    updated_at = excluded.updated_at,
                    source = excluded.source,
                    error_reason = NULL,
                    expected_team_ids_json = COALESCE(excluded.expected_team_ids_json, historical_datasets.expected_team_ids_json),
                    coverage_unit = excluded.coverage_unit,
                    provider_coverage_json = COALESCE(excluded.provider_coverage_json, historical_datasets.provider_coverage_json)
                """,
                (
                    sport, league_id, season, fixture_count, expected_pages, pages_completed,
                    acq_int, enrichment_status, rejected_count, empty_pages_count, now_str, now_str, source, exp_team_ids_json,
                    coverage_unit, provider_coverage_json,
                ),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # Post-write reconciliation: the persisted manifest must agree with the
    # persisted records, otherwise the completion transition is reverted so the
    # manifest and the records can never contradict each other.
    written_status = get_historical_dataset_status(league_id, season, sport=sport)
    if (
        written_status.get("status") != "COMPLETE"
        or int(written_status.get("fixture_count") or 0) != persisted_count
    ):
        mark_historical_dataset_incomplete(
            league_id,
            season,
            fixture_count=persisted_count,
            sport=sport,
            error_reason="completion_reconciliation_mismatch",
        )
        raise ValueError(
            "Cannot mark dataset COMPLETE: the persisted manifest did not reconcile with the "
            "persisted records."
        )


def mark_historical_dataset_incomplete(
    league_id,
    season,
    fixture_count=None,
    source=None,
    sport="football",
    expected_pages=0,
    pages_completed=0,
    acquisition_complete=False,
    enrichment_status="NONE",
    rejected_count=0,
    empty_pages_count=0,
    error_reason=None,
    expected_team_ids=None,
    coverage_unit="pages",
    provider_coverage=None,
):
    """
    Mark or keep a historical dataset status as INCOMPLETE.

    Records the acquisition state truthfully: an INCOMPLETE dataset may still
    carry partial progress (expected/completed coverage units, rejected and
    empty-page counters) but can never claim COMPLETE.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")
    rejected_count = _validate_non_negative_int(rejected_count, "rejected_count")
    empty_pages_count = _validate_non_negative_int(empty_pages_count, "empty_pages_count")
    sport = _validate_text(sport, "sport").lower()
    coverage_unit = _validate_text(coverage_unit, "coverage_unit").lower() if coverage_unit else "pages"
    # The manifest source describes the records actually persisted. A caller that
    # omits `source` never gets a legacy provider constant that could contradict
    # the data (for example ESPN-written NBA rows labelled api_basketball).
    if source is None:
        source = derive_manifest_source(sport, league_id, season) or "unknown"

    if fixture_count is None:
        if sport == "basketball":
            fixture_count = get_historical_basketball_game_count(league_id, season)
        else:
            # The manifest records the approved cohort's size, never the physical
            # total: an INCOMPLETE dataset holding only legacy rows reports 0
            # approved records instead of adopting them.
            fixture_count = get_historical_fixture_count(
                league_id, season, sources=_approved_historical_sources(sport)
            )
    else:
        fixture_count = _validate_non_negative_int(fixture_count, "fixture_count")

    # Coverage counters are recorded facts, never provider objects: a malformed or
    # non-numeric value must not reach the manifest where it would corrupt later
    # reconciliation.
    expected_pages = _validate_non_negative_int(expected_pages, "expected_pages")
    pages_completed = _validate_non_negative_int(pages_completed, "pages_completed")

    acq_int = 1 if acquisition_complete else 0
    now_str = _utc_now()
    exp_team_ids_json = _json_dumps(expected_team_ids, "expected_team_ids") if expected_team_ids is not None else None
    provider_coverage_json = _json_dumps(provider_coverage, "provider_coverage") if provider_coverage is not None else None
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO historical_datasets (
                        sport, league_id, season, status, fixture_count, expected_pages, pages_completed,
                        acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, source, error_reason, expected_team_ids_json, coverage_unit, provider_coverage_json
                    )
                    VALUES (%s, %s, %s, 'INCOMPLETE', %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (sport, league_id, season) DO UPDATE SET
                        status = 'INCOMPLETE',
                        fixture_count = EXCLUDED.fixture_count,
                        expected_pages = EXCLUDED.expected_pages,
                        pages_completed = EXCLUDED.pages_completed,
                        acquisition_complete = EXCLUDED.acquisition_complete,
                        enrichment_status = EXCLUDED.enrichment_status,
                        rejected_count = EXCLUDED.rejected_count,
                        empty_pages_count = EXCLUDED.empty_pages_count,
                        updated_at = EXCLUDED.updated_at,
                        source = EXCLUDED.source,
                        error_reason = EXCLUDED.error_reason,
                        expected_team_ids_json = COALESCE(EXCLUDED.expected_team_ids_json, historical_datasets.expected_team_ids_json),
                        coverage_unit = EXCLUDED.coverage_unit,
                        provider_coverage_json = COALESCE(EXCLUDED.provider_coverage_json, historical_datasets.provider_coverage_json)
                    """,
                    (
                        sport, league_id, season, fixture_count, expected_pages, pages_completed,
                        acq_int, enrichment_status, rejected_count, empty_pages_count, now_str, source, error_reason, exp_team_ids_json,
                        coverage_unit, provider_coverage_json,
                    ),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO historical_datasets (
                    sport, league_id, season, status, fixture_count, expected_pages, pages_completed,
                    acquisition_complete, enrichment_status, rejected_count, empty_pages_count, completed_at, updated_at, source, error_reason, expected_team_ids_json, coverage_unit, provider_coverage_json
                )
                VALUES (?, ?, ?, 'INCOMPLETE', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sport, league_id, season) DO UPDATE SET
                    status = 'INCOMPLETE',
                    fixture_count = excluded.fixture_count,
                    expected_pages = excluded.expected_pages,
                    pages_completed = excluded.pages_completed,
                    acquisition_complete = excluded.acquisition_complete,
                    enrichment_status = excluded.enrichment_status,
                    rejected_count = excluded.rejected_count,
                    empty_pages_count = excluded.empty_pages_count,
                    updated_at = excluded.updated_at,
                    source = excluded.source,
                    error_reason = excluded.error_reason,
                    expected_team_ids_json = COALESCE(excluded.expected_team_ids_json, historical_datasets.expected_team_ids_json),
                    coverage_unit = excluded.coverage_unit,
                    provider_coverage_json = COALESCE(excluded.provider_coverage_json, historical_datasets.provider_coverage_json)
                """,
                (
                    sport, league_id, season, fixture_count, expected_pages, pages_completed,
                    acq_int, enrichment_status, rejected_count, empty_pages_count, now_str, source, error_reason, exp_team_ids_json,
                    coverage_unit, provider_coverage_json,
                ),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_basketball_db():
    """Initialize database tables (compatibility wrapper)."""
    init_db()


# ----------------------------------------------------------------------
# Football prediction storage
# ----------------------------------------------------------------------


def save_prediction(
    fixture_id,
    match_date,
    home_team,
    away_team,
    league,
    markets,
    confidence,
    home_team_id=None,
    away_team_id=None,
    odds_comparison=None,
    prediction_context="PRE_MATCH",
    prediction_record=None,
    features=None,
    model_inputs=None,
    idempotency_key=None,
):
    """
    Save a football prediction exactly once.

    The first saved prediction is authoritative: ``fixture_id`` is the
    idempotency key of this legacy table, so ``idempotency_key`` and the model
    input payloads are accepted for compatibility with callers that also write
    an immutable prediction snapshot. The model inputs are not stored here
    because the predictions table has no column for them; the snapshot written
    by ``save_prediction_snapshot`` is the durable store for them.
    Returns True if inserted, False if fixture already existed.
    """
    fixture_id = _validate_positive_int(fixture_id, "fixture_id")
    _validate_text(match_date, "match_date")
    _validate_text(home_team, "home_team")
    _validate_text(away_team, "away_team")
    _validate_text(league, "league")

    if not isinstance(markets, dict):
        raise ValueError("markets must be a dictionary.")

    # Extract Phase 3 metadata if prediction_record is a contract dict or markets is a contract
    rec = prediction_record if isinstance(prediction_record, dict) else (markets if "model_version" in markets else {})

    if not isinstance(confidence, dict):
        if rec and isinstance(rec.get("confidence"), dict):
            confidence = rec["confidence"]
        else:
            mr = rec.get("calibrated_probabilities", {}).get("match_result", {}) if rec else markets.get("match_result", {})
            if isinstance(mr, dict) and mr:
                top_k = max(mr, key=mr.get)
                confidence = {"label": "Moderate", "top_pick": top_k, "top_probability": mr[top_k]}
            else:
                confidence = {"label": "Unavailable", "top_pick": "None", "top_probability": None}

    required_confidence = ("label", "top_pick")
    missing = [key for key in required_confidence if key not in confidence]
    if missing:
        raise ValueError("confidence is missing required fields: " + ", ".join(missing))

    _validate_text(confidence["label"], "confidence.label")
    _validate_text(confidence["top_pick"], "confidence.top_pick")
    top_probability = _validate_optional_probability(confidence.get("top_probability"), "confidence.top_probability")

    home_team_id = _validate_optional_positive_int(home_team_id, "home_team_id")
    away_team_id = _validate_optional_positive_int(away_team_id, "away_team_id")
    prediction_context = _validate_text(prediction_context, "prediction_context").upper()
    if prediction_context not in ("PRE_MATCH", "LIVE"):
        prediction_context = "PRE_MATCH"

    # Extract Phase 3 fields
    model_version = rec.get("model_version") or getattr(config, "MODEL_VERSION", "v3.0.0")
    feature_version = rec.get("feature_version") or getattr(config, "FEATURE_VERSION", "v3.0.0")
    calibration_version = rec.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    quality_gate = rec.get("quality_gate", "PASS")
    reasons_list = rec.get("reason_codes", [])
    reason_codes_json = _json_dumps(reasons_list, "reason_codes")
    edge_val = rec.get("edge")
    ev_val = rec.get("ev")
    uncertainty_state = rec.get("uncertainty", {}).get("state") if isinstance(rec.get("uncertainty"), dict) else None

    markets_json_str = _json_dumps(markets, "markets")
    odds_json_str = _json_dumps(odds_comparison, "odds_comparison") if odds_comparison is not None else None

    conn, db_type = _connect()

    try:
        now_str = _utc_now()
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO predictions (
                        fixture_id, match_date, home_team, away_team, league,
                        markets_json, confidence_label, top_pick, top_probability,
                        odds_comparison_json, home_team_id, away_team_id,
                        prediction_context, model_version, feature_version,
                        calibration_version, quality_gate, reason_codes_json,
                        edge, ev, uncertainty_state, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (fixture_id) DO NOTHING
                    """,
                    (
                        fixture_id, match_date, home_team, away_team, league,
                        markets_json_str, confidence["label"], confidence["top_pick"], top_probability,
                        odds_json_str, home_team_id, away_team_id,
                        prediction_context, model_version, feature_version,
                        calibration_version, quality_gate, reason_codes_json,
                        edge_val, ev_val, uncertainty_state, now_str,
                    ),
                )
                inserted = cur.rowcount == 1
            conn.commit()
        else:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO predictions (
                    fixture_id, match_date, home_team, away_team, league,
                    markets_json, confidence_label, top_pick, top_probability,
                    odds_comparison_json, home_team_id, away_team_id,
                    prediction_context, model_version, feature_version,
                    calibration_version, quality_gate, reason_codes_json,
                    edge, ev, uncertainty_state, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fixture_id, match_date, home_team, away_team, league,
                    markets_json_str, confidence["label"], confidence["top_pick"], top_probability,
                    odds_json_str, home_team_id, away_team_id,
                    prediction_context, model_version, feature_version,
                    calibration_version, quality_gate, reason_codes_json,
                    edge_val, ev_val, uncertainty_state, now_str,
                ),
            )
            inserted = cursor.rowcount == 1
            conn.commit()

        return inserted

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Football result grading
# ----------------------------------------------------------------------


def record_result(fixture_id, home_goals, away_goals):
    """
    Record the final football result.

    Result writes are idempotent:
    - same result again -> True, no second Elo update
    - different result -> ValueError
    - unknown fixture -> False
    """
    fixture_id = _validate_positive_int(fixture_id, "fixture_id")
    home_goals = _validate_non_negative_int(home_goals, "home_goals")
    away_goals = _validate_non_negative_int(away_goals, "away_goals")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            top_pick, home_team_id, away_team_id, home_team, away_team,
                            actual_home_goals, actual_away_goals
                        FROM predictions
                        WHERE fixture_id = %s
                        FOR UPDATE
                        """,
                        (fixture_id,),
                    )
                    row = cur.fetchone()

                    if row is None:
                        return False

                    (
                        top_pick, home_id, away_id, home_name, away_name,
                        recorded_home_goals, recorded_away_goals,
                    ) = row

                    if recorded_home_goals is not None or recorded_away_goals is not None:
                        if recorded_home_goals == home_goals and recorded_away_goals == away_goals:
                            return True
                        raise ValueError(
                            f"A different result is already recorded for fixture {fixture_id}."
                        )

                    if home_goals > away_goals:
                        actual = "home_win"
                    elif home_goals < away_goals:
                        actual = "away_win"
                    else:
                        actual = "draw"

                    correct = 1 if _normalise_result_pick(top_pick) == actual else 0

                    cur.execute(
                        """
                        UPDATE predictions
                        SET actual_home_goals = %s, actual_away_goals = %s, top_pick_correct = %s
                        WHERE fixture_id = %s
                        """,
                        (home_goals, away_goals, correct, fixture_id),
                    )

                    if home_id is not None and away_id is not None:
                        _update_elo_ratings_postgres(
                            cur, home_id, home_name, away_id, away_name, home_goals, away_goals
                        )

            return True

        else:
            row = conn.execute(
                """
                SELECT
                    top_pick, home_team_id, away_team_id, home_team, away_team,
                    actual_home_goals, actual_away_goals
                FROM predictions
                WHERE fixture_id = ?
                """,
                (fixture_id,),
            ).fetchone()

            if row is None:
                conn.rollback()
                return False

            (
                top_pick, home_id, away_id, home_name, away_name,
                recorded_home_goals, recorded_away_goals,
            ) = row

            if recorded_home_goals is not None or recorded_away_goals is not None:
                if recorded_home_goals == home_goals and recorded_away_goals == away_goals:
                    conn.rollback()
                    return True
                raise ValueError(
                    f"A different result is already recorded for fixture {fixture_id}."
                )

            if home_goals > away_goals:
                actual = "home_win"
            elif home_goals < away_goals:
                actual = "away_win"
            else:
                actual = "draw"

            correct = 1 if _normalise_result_pick(top_pick) == actual else 0

            conn.execute(
                """
                UPDATE predictions
                SET actual_home_goals = ?, actual_away_goals = ?, top_pick_correct = ?
                WHERE fixture_id = ?
                """,
                (home_goals, away_goals, correct, fixture_id),
            )

            if home_id is not None and away_id is not None:
                _update_elo_ratings_sqlite_conn(
                    conn, home_id, home_name, away_id, away_name, home_goals, away_goals
                )

            conn.commit()
            return True

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Football Elo
# ----------------------------------------------------------------------


def get_team_rating(team_id):
    """Return a team's stored Elo rating or default."""
    if team_id is None:
        return elo.DEFAULT_RATING

    team_id = _validate_positive_int(team_id, "team_id")
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute("SELECT rating FROM elo_ratings WHERE team_id = %s", (team_id,))
                row = cur.fetchone()
                return row[0] if row else elo.DEFAULT_RATING
        else:
            row = conn.execute("SELECT rating FROM elo_ratings WHERE team_id = ?", (team_id,)).fetchone()
            return row[0] if row else elo.DEFAULT_RATING
    finally:
        conn.close()


def _update_elo_ratings_postgres(cur, home_id, home_name, away_id, away_name, home_goals, away_goals):
    cur.execute("SELECT rating FROM elo_ratings WHERE team_id = %s", (home_id,))
    home_row = cur.fetchone()
    home_rating = home_row[0] if home_row else elo.DEFAULT_RATING

    cur.execute("SELECT rating FROM elo_ratings WHERE team_id = %s", (away_id,))
    away_row = cur.fetchone()
    away_rating = away_row[0] if away_row else elo.DEFAULT_RATING

    new_home, new_away = elo.update_ratings(home_rating, away_rating, home_goals, away_goals)
    now = _utc_now()

    cur.execute(
        """
        INSERT INTO elo_ratings (team_id, team_name, rating, updated_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (team_id) DO UPDATE SET
            team_name = EXCLUDED.team_name,
            rating = EXCLUDED.rating,
            updated_at = EXCLUDED.updated_at
        """,
        (home_id, home_name, new_home, now),
    )
    cur.execute(
        """
        INSERT INTO elo_ratings (team_id, team_name, rating, updated_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (team_id) DO UPDATE SET
            team_name = EXCLUDED.team_name,
            rating = EXCLUDED.rating,
            updated_at = EXCLUDED.updated_at
        """,
        (away_id, away_name, new_away, now),
    )


def _update_elo_ratings_sqlite_conn(conn, home_id, home_name, away_id, away_name, home_goals, away_goals):
    row_home = conn.execute("SELECT rating FROM elo_ratings WHERE team_id = ?", (home_id,)).fetchone()
    home_rating = row_home[0] if row_home else elo.DEFAULT_RATING

    row_away = conn.execute("SELECT rating FROM elo_ratings WHERE team_id = ?", (away_id,)).fetchone()
    away_rating = row_away[0] if row_away else elo.DEFAULT_RATING

    new_home, new_away = elo.update_ratings(home_rating, away_rating, home_goals, away_goals)
    now = _utc_now()

    conn.execute(
        """
        INSERT INTO elo_ratings (team_id, team_name, rating, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(team_id) DO UPDATE SET
            team_name = excluded.team_name,
            rating = excluded.rating,
            updated_at = excluded.updated_at
        """,
        (home_id, home_name, new_home, now),
    )
    conn.execute(
        """
        INSERT INTO elo_ratings (team_id, team_name, rating, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(team_id) DO UPDATE SET
            team_name = excluded.team_name,
            rating = excluded.rating,
            updated_at = excluded.updated_at
        """,
        (away_id, away_name, new_away, now),
    )


def update_elo_ratings(home_id, home_name, away_id, away_name, home_goals, away_goals):
    """Public wrapper for an atomic Elo update."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.transaction():
                with conn.cursor() as cur:
                    _update_elo_ratings_postgres(cur, home_id, home_name, away_id, away_name, home_goals, away_goals)
        else:
            _update_elo_ratings_sqlite_conn(conn, home_id, home_name, away_id, away_name, home_goals, away_goals)
            conn.commit()

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Reporting
# ----------------------------------------------------------------------


def accuracy_summary():
    """Return graded football prediction accuracy."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT confidence_label, top_pick_correct
                    FROM predictions
                    WHERE top_pick_correct IS NOT NULL
                    """
                )
                rows = cur.fetchall()
        else:
            rows = conn.execute(
                """
                SELECT confidence_label, top_pick_correct
                FROM predictions
                WHERE top_pick_correct IS NOT NULL
                """
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {"total_graded": 0, "overall_accuracy": 0.0, "by_confidence": {}}

    correct_total = sum(int(row[1]) for row in rows)
    summary = {
        "total_graded": len(rows),
        "overall_accuracy": correct_total / len(rows),
        "by_confidence": {},
    }

    for label in ("High", "Moderate", "Toss-up"):
        subset = [int(row[1]) for row in rows if row[0] == label]
        if subset:
            summary["by_confidence"][label] = {
                "count": len(subset),
                "accuracy": sum(subset) / len(subset),
            }

    return summary


def get_pending_fixtures():
    """Return football predictions that have not yet been graded."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT fixture_id, match_date, home_team, away_team
                    FROM predictions
                    WHERE actual_home_goals IS NULL
                    ORDER BY match_date ASC, fixture_id ASC
                    """
                )
                return cur.fetchall()
        else:
            return conn.execute(
                """
                SELECT fixture_id, match_date, home_team, away_team
                FROM predictions
                WHERE actual_home_goals IS NULL
                ORDER BY match_date ASC, fixture_id ASC
                """
            ).fetchall()
    finally:
        conn.close()


def cleanup_non_target_leagues(keep_keywords, dry_run=False):
    """Remove football predictions whose league does not contain keep_keywords."""
    if not isinstance(keep_keywords, (list, tuple, set)):
        raise ValueError("keep_keywords must be a list, tuple, or set.")

    normalized_keywords = [
        kw.strip().lower() for kw in keep_keywords if isinstance(kw, str) and kw.strip()
    ]
    if not normalized_keywords:
        raise ValueError("At least one non-empty cleanup keyword is required.")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute("SELECT id, league FROM predictions")
                rows = cur.fetchall()
                to_delete = [
                    row_id for row_id, league in rows
                    if not any(kw in (league or "").lower() for kw in normalized_keywords)
                ]
                if to_delete and not dry_run:
                    cur.execute("DELETE FROM predictions WHERE id = ANY(%s)", (to_delete,))
            conn.commit()
            return len(to_delete), len(rows)

        else:
            rows = conn.execute("SELECT id, league FROM predictions").fetchall()
            to_delete = [
                row_id for row_id, league in rows
                if not any(kw in (league or "").lower() for kw in normalized_keywords)
            ]
            if to_delete and not dry_run:
                conn.executemany("DELETE FROM predictions WHERE id = ?", [(row_id,) for row_id in to_delete])
            conn.commit()
            return len(to_delete), len(rows)

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Basketball prediction storage
# ----------------------------------------------------------------------


def save_basketball_prediction(
    game_id,
    game_date,
    home_team,
    away_team,
    league,
    markets,
    confidence,
    prediction_context="PRE_MATCH",
    prediction_record=None,
    features=None,
    model_inputs=None,
    idempotency_key=None,
):
    """Save a basketball prediction exactly once.

    As with ``save_prediction``, the game id is this table's idempotency key and
    the model input payloads belong to the immutable prediction snapshot, so the
    compatibility arguments are accepted but not persisted here.
    """
    game_id = _validate_positive_int(game_id, "game_id")
    _validate_text(game_date, "game_date")
    _validate_text(home_team, "home_team")
    _validate_text(away_team, "away_team")
    _validate_text(league, "league")

    if not isinstance(markets, dict):
        raise ValueError("markets must be a dictionary.")

    rec = prediction_record if isinstance(prediction_record, dict) else (markets if "model_version" in markets else {})

    if not isinstance(confidence, dict):
        if rec and isinstance(rec.get("confidence"), dict):
            confidence = rec["confidence"]
        else:
            ml = rec.get("calibrated_probabilities", {}).get("moneyline", {}) if rec else markets.get("moneyline", {})
            if isinstance(ml, dict) and ml:
                top_k = "home_win" if ml.get("home_win", 0) >= ml.get("away_win", 0) else "away_win"
                confidence = {"label": "Moderate", "top_pick": top_k, "top_probability": ml[top_k]}
            else:
                confidence = {"label": "Unavailable", "top_pick": "None", "top_probability": None}

    required_confidence = ("label", "top_pick")
    missing = [key for key in required_confidence if key not in confidence]
    if missing:
        raise ValueError("confidence is missing required fields: " + ", ".join(missing))

    _validate_text(confidence["label"], "confidence.label")
    _validate_text(confidence["top_pick"], "confidence.top_pick")
    top_probability = _validate_optional_probability(confidence.get("top_probability"), "confidence.top_probability")

    prediction_context = _validate_text(prediction_context, "prediction_context").upper()
    if prediction_context not in ("PRE_MATCH", "LIVE"):
        prediction_context = "PRE_MATCH"

    model_version = rec.get("model_version") or getattr(config, "MODEL_VERSION", "v3.0.0")
    feature_version = rec.get("feature_version") or getattr(config, "FEATURE_VERSION", "v3.0.0")
    calibration_version = rec.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    quality_gate = rec.get("quality_gate", "PASS")
    reasons_list = rec.get("reason_codes", [])
    reason_codes_json = _json_dumps(reasons_list, "reason_codes")
    edge_val = rec.get("edge")
    ev_val = rec.get("ev")
    uncertainty_state = rec.get("uncertainty", {}).get("state") if isinstance(rec.get("uncertainty"), dict) else None

    markets_json_str = _json_dumps(markets, "markets")
    conn, db_type = _connect()

    try:
        now_str = _utc_now()
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO basketball_predictions (
                        game_id, game_date, home_team, away_team, league,
                        markets_json, confidence_label, top_pick, top_probability,
                        prediction_context, model_version, feature_version,
                        calibration_version, quality_gate, reason_codes_json,
                        edge, ev, uncertainty_state, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (game_id) DO NOTHING
                    """,
                    (
                        game_id, game_date, home_team, away_team, league,
                        markets_json_str, confidence["label"], confidence["top_pick"], top_probability,
                        prediction_context, model_version, feature_version,
                        calibration_version, quality_gate, reason_codes_json,
                        edge_val, ev_val, uncertainty_state, now_str,
                    ),
                )
                inserted = cur.rowcount == 1
            conn.commit()
        else:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO basketball_predictions (
                    game_id, game_date, home_team, away_team, league,
                    markets_json, confidence_label, top_pick, top_probability,
                    prediction_context, model_version, feature_version,
                    calibration_version, quality_gate, reason_codes_json,
                    edge, ev, uncertainty_state, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game_id, game_date, home_team, away_team, league,
                    markets_json_str, confidence["label"], confidence["top_pick"], top_probability,
                    prediction_context, model_version, feature_version,
                    calibration_version, quality_gate, reason_codes_json,
                    edge_val, ev_val, uncertainty_state, now_str,
                ),
            )
            inserted = cursor.rowcount == 1
            conn.commit()

        return inserted

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_basketball_result(game_id, home_points, away_points):
    """Record a final basketball result."""
    game_id = _validate_positive_int(game_id, "game_id")
    home_points = _validate_non_negative_int(home_points, "home_points")
    away_points = _validate_non_negative_int(away_points, "away_points")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT top_pick, actual_home_points, actual_away_points
                    FROM basketball_predictions
                    WHERE game_id = %s
                    FOR UPDATE
                    """,
                    (game_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return False

                top_pick, recorded_home, recorded_away = row
                if recorded_home is not None or recorded_away is not None:
                    if recorded_home == home_points and recorded_away == away_points:
                        return True
                    raise ValueError(f"A different result is already recorded for game {game_id}.")

                actual = "home_win" if home_points > away_points else ("away_win" if away_points > home_points else "draw")
                correct = 1 if _normalise_result_pick(top_pick) == actual else 0

                cur.execute(
                    """
                    UPDATE basketball_predictions
                    SET actual_home_points = %s, actual_away_points = %s, top_pick_correct = %s
                    WHERE game_id = %s
                    """,
                    (home_points, away_points, correct, game_id),
                )
            conn.commit()
            return True

        else:
            row = conn.execute(
                """
                SELECT top_pick, actual_home_points, actual_away_points
                FROM basketball_predictions
                WHERE game_id = ?
                """,
                (game_id,),
            ).fetchone()

            if row is None:
                conn.rollback()
                return False

            top_pick, recorded_home, recorded_away = row
            if recorded_home is not None or recorded_away is not None:
                if recorded_home == home_points and recorded_away == away_points:
                    conn.rollback()
                    return True
                raise ValueError(f"A different result is already recorded for game {game_id}.")

            actual = "home_win" if home_points > away_points else ("away_win" if away_points > home_points else "draw")
            correct = 1 if _normalise_result_pick(top_pick) == actual else 0

            conn.execute(
                """
                UPDATE basketball_predictions
                SET actual_home_points = ?, actual_away_points = ?, top_pick_correct = ?
                WHERE game_id = ?
                """,
                (home_points, away_points, correct, game_id),
            )
            conn.commit()
            return True

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def basketball_accuracy_summary():
    """Return graded basketball prediction accuracy."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT confidence_label, top_pick_correct
                    FROM basketball_predictions
                    WHERE top_pick_correct IS NOT NULL
                    """
                )
                rows = cur.fetchall()
        else:
            rows = conn.execute(
                """
                SELECT confidence_label, top_pick_correct
                FROM basketball_predictions
                WHERE top_pick_correct IS NOT NULL
                """
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {"total_graded": 0, "overall_accuracy": 0.0, "by_confidence": {}}

    correct_total = sum(int(row[1]) for row in rows)
    summary = {
        "total_graded": len(rows),
        "overall_accuracy": correct_total / len(rows),
        "by_confidence": {},
    }

    for label in ("High", "Moderate", "Toss-up"):
        subset = [int(row[1]) for row in rows if row[0] == label]
        if subset:
            summary["by_confidence"][label] = {
                "count": len(subset),
                "accuracy": sum(subset) / len(subset),
            }

    return summary


def get_pending_basketball_games():
    """Return basketball predictions that have not yet been graded."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT game_id, game_date, home_team, away_team
                    FROM basketball_predictions
                    WHERE actual_home_points IS NULL
                    ORDER BY game_date ASC, game_id ASC
                    """
                )
                return cur.fetchall()
        else:
            return conn.execute(
                """
                SELECT game_id, game_date, home_team, away_team
                FROM basketball_predictions
                WHERE actual_home_points IS NULL
                ORDER BY game_date ASC, game_id ASC
                """
            ).fetchall()
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Dashboard & Recent Predictions Helper Abstraction
# ----------------------------------------------------------------------


def get_recent_predictions(sport="football", limit=20):
    """
    Fetch recent predictions for dashboard rendering.

    Returns list of tuples: (home_team, away_team, league, top_pick, top_probability, confidence_label, date)
    """
    table = "predictions" if sport == "football" else "basketball_predictions"
    date_col = "match_date" if sport == "football" else "game_date"

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT home_team, away_team, league, top_pick, top_probability,
                           confidence_label, {date_col}
                    FROM {table}
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                return cur.fetchall()
        else:
            return conn.execute(
                f"""
                SELECT home_team, away_team, league, top_pick, top_probability,
                       confidence_label, {date_col}
                FROM {table}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    except Exception:
        return []
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Telegram Bot Memory (Bounded at max 50 messages per chat)
# ----------------------------------------------------------------------


def save_telegram_message(chat_id, role, text, timestamp=None):
    """Save a Telegram message into structured database memory."""
    chat_id = str(chat_id)
    _validate_text(role, "role")
    _validate_text(text, "text")
    if timestamp is None:
        timestamp = _utc_now()

    conn, db_type = _connect()

    try:
        now_str = _utc_now()
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO bot_memory (chat_id, role, text, timestamp, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (chat_id, role, text, timestamp, now_str),
                )
                # Enforce max 50 message bound per chat
                cur.execute(
                    """
                    DELETE FROM bot_memory
                    WHERE chat_id = %s AND id NOT IN (
                        SELECT id FROM bot_memory
                        WHERE chat_id = %s
                        ORDER BY id DESC
                        LIMIT 50
                    )
                    """,
                    (chat_id, chat_id),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO bot_memory (chat_id, role, text, timestamp, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (chat_id, role, text, timestamp, now_str),
            )
            conn.execute(
                """
                DELETE FROM bot_memory
                WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM bot_memory
                    WHERE chat_id = ?
                    ORDER BY id DESC
                    LIMIT 50
                )
                """,
                (chat_id, chat_id),
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_recent_telegram_messages(chat_id, limit=50):
    """Fetch recent Telegram messages for a chat ID (chronological order)."""
    chat_id = str(chat_id)
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT role, text, timestamp
                    FROM (
                        SELECT role, text, timestamp, id
                        FROM bot_memory
                        WHERE chat_id = %s
                        ORDER BY id DESC
                        LIMIT %s
                    ) sub
                    ORDER BY id ASC
                    """,
                    (chat_id, limit),
                )
                rows = cur.fetchall()
        else:
            rows = conn.execute(
                """
                SELECT role, text, timestamp
                FROM (
                    SELECT role, text, timestamp, id
                    FROM bot_memory
                    WHERE chat_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (chat_id, limit),
            ).fetchall()

        return [
            {"role": row[0], "text": row[1], "timestamp": row[2]}
            for row in rows
        ]
    except Exception:
        return []
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Persistent API Cache & Request Budget Storage
# ----------------------------------------------------------------------


def get_api_cache(cache_key):
    """Retrieve unexpired cached response from persistent API cache."""
    conn, db_type = _connect()
    now_str = _utc_now()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT response_payload, expires_at
                    FROM api_cache
                    WHERE cache_key = %s
                    """,
                    (cache_key,),
                )
                row = cur.fetchone()
        else:
            row = conn.execute(
                """
                SELECT response_payload, expires_at
                FROM api_cache
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()

        if row is None:
            return None

        payload, expires_at = row
        if expires_at and expires_at < now_str:
            return None

        if isinstance(payload, (dict, list)):
            return payload

        return _json_loads(payload)

    except Exception:
        return None
    finally:
        conn.close()


def set_api_cache(cache_key, endpoint, request_params, response_payload, ttl_seconds):
    """Store response in persistent API cache."""
    conn, db_type = _connect()
    now_dt = datetime.now(timezone.utc)
    fetched_at = now_dt.isoformat()
    expires_dt = datetime.fromtimestamp(now_dt.timestamp() + ttl_seconds, tz=timezone.utc)
    expires_at = expires_dt.isoformat()

    params_json = _json_dumps(request_params, "request_params")
    payload_json = _json_dumps(response_payload, "response_payload")

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_cache (cache_key, endpoint, request_params, response_payload, fetched_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (cache_key) DO UPDATE SET
                        endpoint = EXCLUDED.endpoint,
                        request_params = EXCLUDED.request_params,
                        response_payload = EXCLUDED.response_payload,
                        fetched_at = EXCLUDED.fetched_at,
                        expires_at = EXCLUDED.expires_at
                    """,
                    (cache_key, endpoint, params_json, payload_json, fetched_at, expires_at),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO api_cache (cache_key, endpoint, request_params, response_payload, fetched_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (cache_key) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    request_params = excluded.request_params,
                    response_payload = excluded.response_payload,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
                """,
                (cache_key, endpoint, params_json, payload_json, fetched_at, expires_at),
            )
            conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


def record_api_request(provider, endpoint, request_date=None):
    """Record an API request to track credit consumption."""
    if request_date is None:
        request_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    timestamp = _utc_now()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (provider, timestamp, request_date, endpoint),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint)
                VALUES (?, ?, ?, ?)
                """,
                (provider, timestamp, request_date, endpoint),
            )
            conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


def get_api_request_count(provider, date_pattern, request_type=None):
    """
    Get request count for a provider over a date pattern.

    e.g., date_pattern="2026-09-30" (daily) or date_pattern="2026-09%" (monthly).
    If request_type="historical", counts historical calls + legacy NULL/empty rows.
    If request_type="live", counts live calls.
    If request_type=None, counts total calls regardless of request_type.
    """
    conn, db_type = _connect()

    try:
        placeholder = "%s" if db_type == "postgres" else "?"
        date_op = "LIKE" if "%" in date_pattern else "="

        query_params = [provider, date_pattern]
        type_clause = ""

        if request_type == "historical":
            type_clause = " AND (request_type = 'historical' OR request_type IS NULL OR request_type = '')"
        elif request_type == "live":
            type_clause = f" AND request_type = {placeholder}"
            query_params.append("live")
        elif request_type is not None:
            type_clause = f" AND request_type = {placeholder}"
            query_params.append(str(request_type))

        query = f"SELECT COUNT(*) FROM api_request_counts WHERE provider = {placeholder} AND request_date {date_op} {placeholder}{type_clause}"

        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(query, query_params)
                row = cur.fetchone()
                return row[0] if row else 0
        else:
            try:
                row = conn.execute(query, query_params).fetchone()
                return row[0] if row else 0
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                row = conn.execute(query, query_params).fetchone()
                return row[0] if row else 0
    except Exception:
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


_QUOTA_LEDGER_CORRUPTED = False


def is_quota_ledger_corrupted():
    """
    Check if the quota ledger health is corrupted or untrusted.
    Fails closed (returns True) if in-memory flag is True, persistent state indicates corruption,
    or if persistent health state is missing, unreadable, or database query fails.
    """
    global _QUOTA_LEDGER_CORRUPTED
    if _QUOTA_LEDGER_CORRUPTED:
        return True

    try:
        conn, db_type = _connect()
        try:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute("SELECT is_corrupted FROM quota_ledger_status WHERE id = 1")
                    row = cur.fetchone()
                    if row is None or row[0] == 1:
                        _QUOTA_LEDGER_CORRUPTED = True
                        return True
                    return False
            else:
                row = conn.execute("SELECT is_corrupted FROM quota_ledger_status WHERE id = 1").fetchone()
                if row is None or row[0] == 1:
                    _QUOTA_LEDGER_CORRUPTED = True
                    return True
                return False
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        _QUOTA_LEDGER_CORRUPTED = True
        return True


def _mark_quota_ledger_corrupted(reason):
    """Mark quota ledger corrupted persistently across process restarts and DB initializations."""
    global _QUOTA_LEDGER_CORRUPTED
    _QUOTA_LEDGER_CORRUPTED = True
    now_str = _utc_now()
    try:
        conn, db_type = _connect()
        try:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO quota_ledger_status (id, is_corrupted, corrupted_at, reason)
                        VALUES (1, 1, %s, %s)
                        ON CONFLICT (id) DO UPDATE SET
                            is_corrupted = 1,
                            corrupted_at = EXCLUDED.corrupted_at,
                            reason = EXCLUDED.reason
                        """,
                        (now_str, str(reason)),
                    )
                conn.commit()
            else:
                conn.execute(
                    """
                    INSERT INTO quota_ledger_status (id, is_corrupted, corrupted_at, reason)
                    VALUES (1, 1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        is_corrupted = 1,
                        corrupted_at = excluded.corrupted_at,
                        reason = excluded.reason
                    """,
                    (now_str, str(reason)),
                )
                conn.commit()
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as exc:
        _QUOTA_LEDGER_CORRUPTED = True
        raise RuntimeError(f"Failed to persist quota ledger corruption state: {exc}") from exc


def restore_quota_ledger_trust(operator_reason):
    """
    Explicit, auditable recovery operation to restore quota ledger trust after verifying ledger state.
    Must durably persist recovery in quota_ledger_status before clearing in-memory corruption flag.
    Raises RuntimeError if persistent DB update fails.
    """
    _validate_text(operator_reason, "operator_reason")
    global _QUOTA_LEDGER_CORRUPTED
    now_str = _utc_now()
    try:
        conn, db_type = _connect()
        try:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO quota_ledger_status (id, is_corrupted, corrupted_at, reason)
                        VALUES (1, 0, NULL, %s)
                        ON CONFLICT (id) DO UPDATE SET
                            is_corrupted = 0,
                            corrupted_at = NULL,
                            reason = EXCLUDED.reason
                        """,
                        (f"RECOVERED: {operator_reason} at {now_str}",),
                    )
                conn.commit()
            else:
                conn.execute(
                    """
                    INSERT INTO quota_ledger_status (id, is_corrupted, corrupted_at, reason)
                    VALUES (1, 0, NULL, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        is_corrupted = 0,
                        corrupted_at = NULL,
                        reason = excluded.reason
                    """,
                    (f"RECOVERED: {operator_reason} at {now_str}",),
                )
                conn.commit()
            _QUOTA_LEDGER_CORRUPTED = False
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as exc:
        _QUOTA_LEDGER_CORRUPTED = True
        raise RuntimeError(f"Failed to durably persist quota ledger trust recovery: {exc}") from exc


def reset_quota_ledger_corruption_flag():
    """Reset the persistent quota ledger corruption flag (wrapper around restore_quota_ledger_trust for testing)."""
    restore_quota_ledger_trust("Explicit reset via reset_quota_ledger_corruption_flag")


def reserve_api_request(provider, date_pattern, request_date, endpoint, limit, request_type, global_limit=None):
    """
    Atomically reserve one API request credit if current usage is below limit.

    Enforces both:
    1. Overall daily credit limit for provider on request_date (global_limit).
    2. Specific limit for request_type (e.g., limit <= 50 for historical).

    Accepts ONLY request_type in ('historical', 'live'). Rejects missing, empty, or unsupported values with ValueError.
    Returns True if reserved successfully, False if quota exhausted.
    Fails closed by raising RuntimeError on database connection/query failures.
    """
    if not isinstance(request_type, str) or not request_type.strip():
        raise ValueError(f"request_type must be a non-empty string ('historical' or 'live'). Received: {request_type!r}")

    req_type = request_type.strip().lower()
    if req_type not in ("historical", "live"):
        raise ValueError(f"Unsupported request_type: {request_type!r}. Must be 'historical' or 'live'.")

    limit = _validate_non_negative_int(limit, "limit")
    if req_type == "historical":
        limit = min(limit, 50)

    if global_limit is None:
        overall_cap = limit
    else:
        overall_cap = min(_validate_non_negative_int(global_limit, "global_limit"), limit) if req_type == "live" else _validate_non_negative_int(global_limit, "global_limit")

    hist_cap = min(limit, 50) if req_type == "historical" else limit

    if is_quota_ledger_corrupted():
        raise RuntimeError("Quota ledger state unestablished or corrupted; failing closed persistently until manual operator recovery.")

    timestamp = _utc_now()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            lock_key = f"{provider}:{request_date}"
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))
                    if "%" in date_pattern:
                        cur.execute(
                            """
                            INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint, request_type)
                            SELECT %s, %s, %s, %s, %s
                            WHERE (
                                SELECT COUNT(*) FROM api_request_counts
                                WHERE provider = %s AND request_date LIKE %s
                            ) < %s
                            AND (
                                %s != 'historical' OR (
                                    SELECT COUNT(*) FROM api_request_counts
                                    WHERE provider = %s AND request_date LIKE %s AND (request_type = 'historical' OR request_type IS NULL OR request_type = '')
                                ) < %s
                            )
                            RETURNING id
                            """,
                            (
                                provider, timestamp, request_date, endpoint, req_type,
                                provider, date_pattern, overall_cap,
                                req_type, provider, date_pattern, hist_cap
                            ),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint, request_type)
                            SELECT %s, %s, %s, %s, %s
                            WHERE (
                                SELECT COUNT(*) FROM api_request_counts
                                WHERE provider = %s AND request_date = %s
                            ) < %s
                            AND (
                                %s != 'historical' OR (
                                    SELECT COUNT(*) FROM api_request_counts
                                    WHERE provider = %s AND request_date = %s AND (request_type = 'historical' OR request_type IS NULL OR request_type = '')
                                ) < %s
                            )
                            RETURNING id
                            """,
                            (
                                provider, timestamp, request_date, endpoint, req_type,
                                provider, request_date, overall_cap,
                                req_type, provider, request_date, hist_cap
                            ),
                        )
                    row = cur.fetchone()
                    return row is not None

        else:
            conn.isolation_level = None  # Autocommit mode for explicit BEGIN IMMEDIATE transaction control
            try:
                conn.execute("BEGIN IMMEDIATE")
                if "%" in date_pattern:
                    row_total = conn.execute(
                        "SELECT COUNT(*) FROM api_request_counts WHERE provider = ? AND request_date LIKE ?",
                        (provider, date_pattern),
                    ).fetchone()
                else:
                    row_total = conn.execute(
                        "SELECT COUNT(*) FROM api_request_counts WHERE provider = ? AND request_date = ?",
                        (provider, request_date),
                    ).fetchone()
                total_count = row_total[0] if row_total else 0

                if total_count >= overall_cap:
                    conn.execute("ROLLBACK")
                    return False

                if req_type == "historical":
                    if "%" in date_pattern:
                        row_hist = conn.execute(
                            "SELECT COUNT(*) FROM api_request_counts WHERE provider = ? AND request_date LIKE ? AND (request_type = 'historical' OR request_type IS NULL OR request_type = '')",
                            (provider, date_pattern),
                        ).fetchone()
                    else:
                        row_hist = conn.execute(
                            "SELECT COUNT(*) FROM api_request_counts WHERE provider = ? AND request_date = ? AND (request_type = 'historical' OR request_type IS NULL OR request_type = '')",
                            (provider, request_date),
                        ).fetchone()
                    hist_count = row_hist[0] if row_hist else 0
                    if hist_count >= hist_cap:
                        conn.execute("ROLLBACK")
                        return False

                conn.execute(
                    """
                    INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint, request_type)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (provider, timestamp, request_date, endpoint, req_type),
                )
                conn.execute("COMMIT")
                return True

            except sqlite3.OperationalError as op_err:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                # Table missing -> fail closed persistently
                # (must not authorize requests when prior quota state is unestablished)
                if "no such table" in str(op_err).lower():
                    _mark_quota_ledger_corrupted("api_request_counts table missing")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise RuntimeError("api_request_counts table missing; failing closed persistently because prior daily usage is unestablished.")

                raise

            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    except Exception as exc:
        raise RuntimeError(f"Database quota reservation error; failing closed: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ----------------------------------------------------------------------
# Historical Fixture Storage Functions
# ----------------------------------------------------------------------


def _parse_strict_int(val):
    """
    Strictly parse an integer value.

    Rejects:
    - bool (True, False)
    - float or string float representations (1.9, "1.9", 1.0, "1.0", NaN, Infinity)
    - non-canonical integer strings, empty strings, dicts, lists, objects
    Accepts:
    - genuine int
    - canonical integer strings (e.g. "123", "-5", "0")
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        val_str = val.strip()
        if not val_str:
            return None
        if val_str.startswith("-") or val_str.startswith("+"):
            digits = val_str[1:]
        else:
            digits = val_str
        if digits.isdigit():
            try:
                return int(val_str)
            except ValueError:
                return None
    return None


def validate_historical_fixture(item, target_league_id=None, target_season=None, cutoff=None, require_completed=False):
    """
    Validate a raw historical fixture item against ingestion integrity rules.

    Checks:
    - Fixture ID: present, positive int, non-boolean, strict integer.
    - Kickoff Timestamp: present, valid ISO-8601 string, must be timezone-aware (rejects naive), normalized to UTC ISO-8601.
    - Temporal cutoff: if cutoff is provided, kickoff must be strictly before cutoff.
    - Team Structure: home & away team IDs present, positive strict int, home_id != away_id, names non-empty strings.
    - Dataset Identity: if payload contains league.id or league.season, matches target_league_id / target_season.
    - Results: non-negative strict integer goals for completed FT/AET/PEN fixtures.
    """
    if not isinstance(item, dict):
        return False, "fixture_item_not_dict", None

    fixture_obj = item.get("fixture")
    if not isinstance(fixture_obj, dict):
        return False, "missing_or_invalid_fixture_object", None

    # A. FIXTURE ID
    fid = _parse_strict_int(fixture_obj.get("id"))
    if fid is None or fid <= 0:
        return False, "missing_invalid_or_non_positive_fixture_id", None

    # B. KICKOFF TIMESTAMP
    date_str = fixture_obj.get("date")
    if not date_str or not isinstance(date_str, str):
        return False, "missing_kickoff_timestamp", None

    try:
        iso_str = date_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            return False, "timezone_naive_kickoff_timestamp", None
        dt_utc = dt.astimezone(timezone.utc)
        norm_kickoff = dt_utc.isoformat()
    except (ValueError, TypeError):
        return False, "malformed_kickoff_timestamp", None

    import time_utils
    if cutoff is not None:
        if not time_utils.is_strictly_before(norm_kickoff, cutoff):
            return False, "kickoff_not_before_cutoff", None

    # C. TEAM STRUCTURE
    teams_obj = item.get("teams")
    if not isinstance(teams_obj, dict):
        return False, "missing_or_invalid_teams_object", None

    home_obj = teams_obj.get("home")
    away_obj = teams_obj.get("away")
    if not isinstance(home_obj, dict) or not isinstance(away_obj, dict):
        return False, "missing_home_or_away_team_object", None

    h_id = _parse_strict_int(home_obj.get("id"))
    a_id = _parse_strict_int(away_obj.get("id"))

    if h_id is None or h_id <= 0:
        return False, "missing_invalid_or_non_positive_home_team_id", None
    if a_id is None or a_id <= 0:
        return False, "missing_invalid_or_non_positive_away_team_id", None

    if h_id == a_id:
        return False, "identical_home_and_away_team_ids", None

    h_name = home_obj.get("name")
    away_name = away_obj.get("name")
    if not isinstance(h_name, str) or not h_name.strip():
        return False, "missing_or_empty_home_team_name", None
    if not isinstance(away_name, str) or not away_name.strip():
        return False, "missing_or_empty_away_team_name", None

    # D. DATASET IDENTITY
    league_obj = item.get("league")
    if isinstance(league_obj, dict):
        raw_p_league_id = league_obj.get("id")
        if raw_p_league_id is not None:
            p_league_id = _parse_strict_int(raw_p_league_id)
            if p_league_id is None:
                return False, "invalid_payload_league_id", None

            if target_league_id is not None and p_league_id != target_league_id:
                return False, f"conflicting_league_id ({p_league_id} != {target_league_id})", None

        raw_p_season = league_obj.get("season")
        if raw_p_season is not None:
            p_season = _parse_strict_int(raw_p_season)
            if p_season is None:
                return False, "invalid_payload_season", None

            if target_season is not None and p_season != target_season:
                return False, f"conflicting_season ({p_season} != {target_season})", None

    # E. VALIDATE RESULTS
    status_short = fixture_obj.get("status", {}).get("short") if isinstance(fixture_obj.get("status"), dict) else None
    goals_obj = item.get("goals")

    is_completed = status_short in ("FT", "AET", "PEN")
    if require_completed and not is_completed:
        return False, f"fixture_not_completed (status={status_short})", None

    h_goals = None
    a_goals = None
    if isinstance(goals_obj, dict):
        raw_h_goals = goals_obj.get("home")
        raw_a_goals = goals_obj.get("away")

        if raw_h_goals is not None:
            h_goals = _parse_strict_int(raw_h_goals)
            if h_goals is None or h_goals < 0:
                return False, "invalid_or_negative_home_goals", None

        if raw_a_goals is not None:
            a_goals = _parse_strict_int(raw_a_goals)
            if a_goals is None or a_goals < 0:
                return False, "invalid_or_negative_away_goals", None

    if is_completed:
        if h_goals is None or a_goals is None:
            return False, f"completed_fixture_missing_goals (status={status_short})", None

    # Build normalized fixture copy
    normalized = dict(item)

    norm_fixture = dict(fixture_obj)
    norm_fixture["id"] = fid
    norm_fixture["date"] = norm_kickoff
    normalized["fixture"] = norm_fixture

    norm_teams = dict(teams_obj)
    norm_home = dict(home_obj)
    norm_home["id"] = h_id
    norm_home["name"] = h_name.strip()
    norm_away = dict(away_obj)
    norm_away["id"] = a_id
    norm_away["name"] = away_name.strip()
    norm_teams["home"] = norm_home
    norm_teams["away"] = norm_away
    normalized["teams"] = norm_teams

    if isinstance(goals_obj, dict):
        norm_goals = dict(goals_obj)
        norm_goals["home"] = h_goals
        norm_goals["away"] = a_goals
        normalized["goals"] = norm_goals

    norm_league = dict(league_obj) if isinstance(league_obj, dict) else {}
    if target_league_id is not None and norm_league.get("id") is None:
        norm_league["id"] = target_league_id
    if target_season is not None and norm_league.get("season") is None:
        norm_league["season"] = target_season
    normalized["league"] = norm_league

    return True, "valid", normalized


def list_team_identities(sport=None):
    """List persisted team identity mappings in stable order (read-only)."""
    sport_filter = _validate_text(sport, "sport").lower() if sport else None
    conn, db_type = _connect()
    try:
        sql = (
            "SELECT sport, canonical_id, provider, provider_team_id, "
            "normalized_name, display_name, league_id FROM team_identities"
        )
        params = ()
        if sport_filter:
            sql += " WHERE sport = %s" if db_type == "postgres" else " WHERE sport = ?"
            params = (sport_filter,)
        sql += " ORDER BY sport, normalized_name, provider, provider_team_id"
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall() or []
        else:
            rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [
        {
            "sport": row[0], "canonical_id": row[1], "provider": row[2],
            "provider_team_id": row[3], "normalized_name": row[4],
            "display_name": row[5], "league_id": row[6],
        }
        for row in rows
    ]


def save_team_identity(
    sport,
    canonical_id,
    provider,
    provider_team_id,
    normalized_name,
    display_name,
    league_id=None,
):
    """
    Store or update a provider-to-canonical team identity mapping.
    Rejects silent reassignments when an existing mapping points to a different canonical team.
    """
    sport = _validate_text(sport, "sport").lower()
    canonical_id = _validate_text(canonical_id, "canonical_id")
    provider = _validate_text(provider, "provider").lower()
    if provider in {"mixed", "reconciled", "unknown"}:
        raise ValueError(f"Invalid team identity provider: {provider}")
    provider_team_id = str(provider_team_id).strip()
    if not provider_team_id:
        raise ValueError("provider_team_id cannot be empty.")
    normalized_name = _validate_text(normalized_name, "normalized_name")
    display_name = _validate_text(display_name, "display_name")
    league_id = _validate_optional_positive_int(league_id, "league_id")

    existing = get_team_identity_by_provider(sport, provider, provider_team_id)
    if existing and existing["canonical_id"] != canonical_id:
        raise ValueError(
            f"Team identity conflict: provider {provider} ID {provider_team_id} already mapped to "
            f"'{existing['canonical_id']}', cannot reassign to '{canonical_id}'."
        )

    now_str = _utc_now()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO team_identities (
                        sport, canonical_id, provider, provider_team_id,
                        normalized_name, display_name, league_id, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (sport, provider, provider_team_id) DO UPDATE SET
                        canonical_id = EXCLUDED.canonical_id,
                        normalized_name = EXCLUDED.normalized_name,
                        display_name = EXCLUDED.display_name,
                        league_id = COALESCE(EXCLUDED.league_id, team_identities.league_id),
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        sport, canonical_id, provider, provider_team_id,
                        normalized_name, display_name, league_id, now_str, now_str,
                    ),
                )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT INTO team_identities (
                    sport, canonical_id, provider, provider_team_id,
                    normalized_name, display_name, league_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sport, provider, provider_team_id) DO UPDATE SET
                    canonical_id = excluded.canonical_id,
                    normalized_name = excluded.normalized_name,
                    display_name = excluded.display_name,
                    league_id = COALESCE(excluded.league_id, team_identities.league_id),
                    updated_at = excluded.updated_at
                """,
                (
                    sport, canonical_id, provider, provider_team_id,
                    normalized_name, display_name, league_id, now_str, now_str,
                ),
            )
            conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_team_identity_by_provider(sport, provider, provider_team_id):
    """
    Retrieve team identity record by provider and provider_team_id.
    """
    sport = _validate_text(sport, "sport").lower()
    provider = _validate_text(provider, "provider").lower()
    provider_team_id = str(provider_team_id).strip()

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT sport, canonical_id, provider, provider_team_id,
                           normalized_name, display_name, league_id
                    FROM team_identities
                    WHERE sport = %s AND provider = %s AND provider_team_id = %s
                    """,
                    (sport, provider, provider_team_id),
                )
                row = cur.fetchone()
        else:
            row = conn.execute(
                """
                SELECT sport, canonical_id, provider, provider_team_id,
                       normalized_name, display_name, league_id
                FROM team_identities
                WHERE sport = ? AND provider = ? AND provider_team_id = ?
                """,
                (sport, provider, provider_team_id),
            ).fetchone()

        if not row:
            return None

        return {
            "sport": row[0],
            "canonical_id": row[1],
            "provider": row[2],
            "provider_team_id": row[3],
            "normalized_name": row[4],
            "display_name": row[5],
            "league_id": row[6],
        }
    finally:
        conn.close()


def get_team_identities_by_league(sport, league_id):
    """Retrieve all canonical team IDs registered for a sport and league_id."""
    sport = _validate_text(sport, "sport").lower()
    league_id = _validate_optional_positive_int(league_id, "league_id")
    if not league_id:
        return []

    conn, db_type = _connect()
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT canonical_id FROM team_identities WHERE sport = %s AND league_id = %s",
                    (sport, league_id),
                )
                rows = cur.fetchall()
        else:
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT canonical_id FROM team_identities WHERE sport = ? AND league_id = ?",
                (sport, league_id),
            ).fetchall()
        return sorted(list({r[0] for r in rows if r and r[0]}))
    finally:
        conn.close()


def get_team_identities_by_canonical_id(sport, canonical_id):
    """
    Retrieve team identity records matching canonical_id.
    """
    sport = _validate_text(sport, "sport").lower()
    canonical_id = _validate_text(canonical_id, "canonical_id")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT sport, canonical_id, provider, provider_team_id,
                           normalized_name, display_name, league_id
                    FROM team_identities
                    WHERE sport = %s AND canonical_id = %s
                    """,
                    (sport, canonical_id),
                )
                rows = cur.fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sport, canonical_id, provider, provider_team_id,
                       normalized_name, display_name, league_id
                FROM team_identities
                WHERE sport = ? AND canonical_id = ?
                """,
                (sport, canonical_id),
            ).fetchall()

        results = []
        for row in rows:
            results.append({
                "sport": row[0],
                "canonical_id": row[1],
                "provider": row[2],
                "provider_team_id": row[3],
                "normalized_name": row[4],
                "display_name": row[5],
                "league_id": row[6],
            })
        return results
    finally:
        conn.close()


def get_team_identities_by_normalized_name(sport, normalized_name, league_id=None):
    """
    Retrieve team identity records matching normalized_name (and optional league_id).
    """
    sport = _validate_text(sport, "sport").lower()
    normalized_name = _validate_text(normalized_name, "normalized_name")
    league_id = _validate_optional_positive_int(league_id, "league_id")

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if league_id:
                    cur.execute(
                        """
                        SELECT sport, canonical_id, provider, provider_team_id,
                               normalized_name, display_name, league_id
                        FROM team_identities
                        WHERE sport = %s AND normalized_name = %s AND league_id = %s
                        """,
                        (sport, normalized_name, league_id),
                    )
                else:
                    cur.execute(
                        """
                        SELECT sport, canonical_id, provider, provider_team_id,
                               normalized_name, display_name, league_id
                        FROM team_identities
                        WHERE sport = %s AND normalized_name = %s
                        """,
                        (sport, normalized_name),
                    )
                rows = cur.fetchall()
        else:
            if league_id:
                rows = conn.execute(
                    """
                    SELECT sport, canonical_id, provider, provider_team_id,
                           normalized_name, display_name, league_id
                    FROM team_identities
                    WHERE sport = ? AND normalized_name = ? AND league_id = ?
                    """,
                    (sport, normalized_name, league_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT sport, canonical_id, provider, provider_team_id,
                           normalized_name, display_name, league_id
                    FROM team_identities
                    WHERE sport = ? AND normalized_name = ?
                    """,
                    (sport, normalized_name),
                ).fetchall()

        results = []
        for row in rows:
            results.append({
                "sport": row[0],
                "canonical_id": row[1],
                "provider": row[2],
                "provider_team_id": row[3],
                "normalized_name": row[4],
                "display_name": row[5],
                "league_id": row[6],
            })
        return results
    finally:
        conn.close()


_PROVENANCE_WRITER_SOURCES = (
    "openfootball_json",
    "openfootball_txt",
    "openfootball_internationals",
    "openligadb",
    "football_data_csv",
    "football_data_org",
    "soccerdata",
    "soccerdata_fbref",
    "soccerdata_match_history",
    "soccerdata_sofascore",
    "espn_url",
    "api_basketball",
)

# Retired live-provider namespaces. Records persisted under these labels are
# never merged into an approved historical record; when one already describes the
# same logical fixture as an approved record, that overlap is counted and
# reported for reconciliation instead of being silently tolerated.
_FOOTBALL_LEGACY_IDENTITY_PROVIDERS = (
    "api_football",
    "football_data_org",
)

# Cross-provider canonical fixture identity is reconciled only between the
# approved historical football acquisition providers (the record's own provider
# attribution, not the writer label of a whole page). A row owned by a legacy
# namespace stays addressable by its exact (source, fixture_id) key but is never
# an identity-match target, and a legacy record never identity-matches into an
# approved historical row: that merge would rewrite provenance and discard the
# provider-native ids live and historical lookups rely on.
_FOOTBALL_APPROVED_IDENTITY_PROVIDERS = tuple(
    getattr(
        config,
        "FOOTBALL_APPROVED_HISTORICAL_PROVIDERS",
        (
            "openfootball_json",
            "openfootball_txt",
            "openfootball_internationals",
            "openligadb",
            "football_data_csv",
            "soccerdata_fbref",
            "soccerdata_match_history",
        ),
    )
)


def merge_historical_fixture_metadata(existing_item, incoming_item):
    """
    Merge verified provider metadata into an already persisted football fixture.

    Returns ``(merged_item, added_fields, conflicts)``.

    The rule is the same one used for basketball: a re-acquisition enriches a
    stored fixture instead of being discarded, and it can only ever add evidence.

    - ``fixture.id``, ``fixture.date``, a completed ``fixture.status.short``,
      league identity, team ids/names and the final score are never rewritten;
    - a field is written only when the persisted row has no value (or an explicit
      unknown), so a verified value is never replaced by a null, an unclassified
      value or a merely different one;
    - differing values are recorded as conflicts and the persisted value is kept;
    - ``provider_provenance`` and ``field_provenance`` are merged key by key so
      field-level attribution accumulates across providers;
    - each applied enrichment appends to ``enrichment_history`` for auditability.
    """
    import copy

    existing_item = existing_item if isinstance(existing_item, dict) else {}
    incoming_item = incoming_item if isinstance(incoming_item, dict) else {}

    merged = copy.deepcopy(existing_item)
    added = []
    conflicts = []

    def _conflict(path, kept, discarded):
        conflicts.append({"field": path, "kept": kept, "discarded": discarded})

    def _unknown(value):
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip() == "" or value.strip().lower() in {"unknown", "unclassified", "null", "none"}
        if isinstance(value, (list, tuple, dict)):
            return len(value) == 0
        return False

    def _merge(existing_obj, incoming_obj, path):
        for key, incoming_value in incoming_obj.items():
            field_path = f"{path}.{key}" if path else str(key)
            if key not in existing_obj:
                if not _unknown(incoming_value):
                    existing_obj[key] = copy.deepcopy(incoming_value)
                    added.append(field_path)
                continue

            existing_value = existing_obj[key]

            if isinstance(existing_value, dict) and isinstance(incoming_value, dict):
                _merge(existing_value, incoming_value, field_path)
                continue

            if _unknown(existing_value) and not _unknown(incoming_value):
                existing_obj[key] = copy.deepcopy(incoming_value)
                added.append(field_path)
                continue

            if _unknown(incoming_value):
                # A null/unknown incoming value never overwrites a real one.
                continue

            if isinstance(existing_value, list) and isinstance(incoming_value, list):
                if existing_value != incoming_value:
                    _conflict(field_path, existing_value, incoming_value)
                continue

            if existing_value != incoming_value:
                _conflict(field_path, existing_value, incoming_value)

    _merge(merged, incoming_item, "")

    if added or conflicts:
        history = merged.get("enrichment_history") if isinstance(merged.get("enrichment_history"), list) else []
        entry = {
            "at": _utc_now(),
            "fields": sorted(set(added)),
            "conflicts": conflicts[:10],
        }
        last_entry = history[-1] if history else None
        already_recorded = (
            not added
            and isinstance(last_entry, dict)
            and last_entry.get("fields") == entry["fields"]
            and last_entry.get("conflicts") == entry["conflicts"]
        )
        if not already_recorded:
            merged["enrichment_history"] = history[-19:] + [entry]

    return merged, sorted(set(added)), conflicts


def _football_persisted_value(fixture_payload, *path, default=None):
    """Read a nested value from a persisted fixture payload without raising."""
    current = fixture_payload
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return default
        current = current[key]
    return current


def _football_fixture_kickoff_date(value):
    """
    Return the UTC calendar date of a kickoff timestamp, or None.

    Canonical logical identity spans providers, so kickoff text is normalised to
    a UTC date rather than compared as a raw string (providers disagree on the
    separator and offset format). A time-of-day change keeps the same identity; a
    different date does not, so a rescheduled fixture is never merged blindly.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text_value = value.strip()
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return text_value[:10] if len(text_value) >= 10 and text_value[4] == "-" else None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.date().isoformat()


def _football_row_identity(row):
    """
    Return the canonical logical identity of a persisted football fixture row.

    The row layout is ``(fixture_id, source, raw_json, canonical_home_id,
    canonical_away_id, kickoff_at, ...)``. A row without both canonical ids or a
    readable kickoff has no usable logical identity and is never identity-matched.
    """
    try:
        canonical_home = row[3]
        canonical_away = row[4]
        kickoff_date = _football_fixture_kickoff_date(row[5])
    except (IndexError, TypeError):
        return None
    if not canonical_home or not canonical_away or not kickoff_date:
        return None
    return (str(canonical_home), str(canonical_away), kickoff_date)


def _football_row_provider(row):
    """
    Provider that owns a persisted football fixture row.

    The record's own ``provider_provenance.provider`` is authoritative because a
    page may be persisted under a writer label (``mixed``, ``soccerdata``,
    ``internal_db``) that does not identify the acquisition source. The stored
    ``source`` column is only a fallback for rows whose payload carries no
    provider attribution.
    """
    try:
        stored_source = str(row[1] or "").strip()
        raw_json_value = row[2]
    except (IndexError, TypeError):
        return ""

    if isinstance(raw_json_value, (str, bytes)) and raw_json_value:
        try:
            payload = _json_loads(raw_json_value)
        except Exception:  # noqa: BLE001 - attribution is evidence, never fatal
            payload = None
        if isinstance(payload, dict):
            provenance = payload.get("provider_provenance")
            if isinstance(provenance, dict):
                name = provenance.get("provider")
                if isinstance(name, str) and name.strip():
                    return name.strip()
    return stored_source


def _football_identity_allowed(provider_name):
    """True when a record may take part in cross-provider canonical matching."""
    return str(provider_name or "").strip() in _FOOTBALL_APPROVED_IDENTITY_PROVIDERS


def _football_is_legacy_provider(provider_name):
    """True for the retired live namespaces that stay isolated by contract."""
    return str(provider_name or "").strip() in _FOOTBALL_LEGACY_IDENTITY_PROVIDERS


def _football_provider_name(item, fallback_source):
    """Provider label of a fixture record, falling back to the writer's source."""
    provenance = item.get("provider_provenance") if isinstance(item, dict) else None
    if isinstance(provenance, dict):
        name = provenance.get("provider")
        if isinstance(name, str) and name.strip():
            return name.strip()
    fallback = str(fallback_source or "").strip()
    return fallback or "unknown"


def _football_apply_provider_evidence(payload, provider_name, fixture_id):
    """
    Attach provider attribution and provider-native ids to a fixture payload.

    Returns ``(payload, changed_fields)``. Attribution is additive and never
    rewrites the record owner:

    - ``provider_provenance.provider`` is the persisted row's own provider and is
      only filled when absent;
    - ``provider_provenance.providers`` lists every provider that contributed to
      the same logical fixture;
    - ``provider_fixture_ids`` keeps each provider's own native fixture id, so a
      cross-provider match never destroys the ids needed to re-query a source.
    """
    if not isinstance(payload, dict):
        return payload, []

    provider_name = str(provider_name or "").strip() or "unknown"
    changed = []
    payload = dict(payload)

    provenance = payload.get("provider_provenance")
    provenance = dict(provenance) if isinstance(provenance, dict) else {}
    if not str(provenance.get("provider") or "").strip():
        provenance["provider"] = provider_name
        changed.append("provider_provenance.provider")

    existing_list = provenance.get("providers") if isinstance(provenance.get("providers"), list) else []
    existing_providers = [p.strip() for p in existing_list if isinstance(p, str) and p.strip()]
    merged_providers = sorted(set(existing_providers) | {provider_name})
    if merged_providers != existing_providers:
        provenance["providers"] = merged_providers
        changed.append("provider_provenance.providers")
    if provenance:
        payload["provider_provenance"] = provenance

    native_ids = payload.get("provider_fixture_ids")
    native_ids = dict(native_ids) if isinstance(native_ids, dict) else {}
    try:
        native_id = int(fixture_id)
    except (TypeError, ValueError):
        native_id = fixture_id
    if native_ids.get(provider_name) != native_id:
        native_ids[provider_name] = native_id
        changed.append("provider_fixture_ids." + provider_name)
    if native_ids:
        payload["provider_fixture_ids"] = native_ids

    return payload, changed


def save_historical_fixtures(fixtures, league_id, season, source="api_football", cutoff=None, require_completed=False):
    """
    Save canonical historical fixtures into persistent storage.

    Fixtures are keyed by their canonical identity (home/away canonical teams,
    competition, season and kickoff), so records from the approved football
    sources (direct Football-Data.co.uk CSV, SoccerData FBref/MatchHistory/
    Sofascore) deduplicate against each other even when their provider-native IDs
    differ. Per-record `provider_provenance` is preserved; the `source` argument
    only describes the writer, never overwriting record-level attribution.
    Legacy provenance labels (including `api_football`) remain readable for stored
    historical records.

    Idempotent and additive: a fixture that already exists is enriched with the
    metadata the new attempt actually verified (missing statistics, field-level
    provenance, reconciliation evidence and missing canonical team ids) instead of
    being discarded. A completed result, the kickoff and the stored identity are
    never rewritten, and a verified value is never replaced by a null or a
    conflicting one (conflicts are reported).

    Returns dict with ``total``, ``valid``, ``inserted``, ``enriched``,
    ``already_existing``, ``duplicates_skipped``, ``rejected_count``,
    ``rejection_reasons``, ``metadata_conflicts`` and ``db_write_duration``.
    """
    # Frozen football historical storage scope.
    # Historical football persistence is intentionally limited to 2019-2026 and configured leagues.
    import team_identity

    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    allowed_seasons = set(getattr(config, "TARGET_SEASONS", [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]))

    # The generic target range is not the whole documented scope: a tournament
    # edition whose match total is independently documented (for example the FIFA
    # World Cup 2018) is storable even when its season falls outside that range.
    # Only documented editions of this same competition are admitted, so the
    # allow-list is never widened in a way that accepts an arbitrary season.
    documented_tournament_editions = set()
    documented_editions_helper = getattr(config, "documented_football_tournament_editions", None)
    if callable(documented_editions_helper):
        documented_tournament_editions = set(documented_editions_helper(league_id) or set())
    allowed_seasons |= documented_tournament_editions

    if season not in allowed_seasons:
        raise ValueError(
            f"Football historical storage only supports seasons "
            f"{sorted(allowed_seasons)}; received season={season}."
        )

    allowed_leagues = set(getattr(config, "ALLOWED_LEAGUE_IDS", []))

    if league_id not in allowed_leagues:
        raise ValueError(
            f"Football historical storage only supports configured leagues "
            f"{sorted(allowed_leagues)}; received league_id={league_id}."
        )

    if not isinstance(fixtures, (list, tuple)):
        raise ValueError("fixtures must be a list or tuple.")

    valid_fixtures = []
    seen_ids = set()
    dup_count = 0
    rejected_count = 0
    rejection_reasons = {}

    for item in fixtures:
        is_valid, reason, norm_item = validate_historical_fixture(
            item, target_league_id=league_id, target_season=season, cutoff=cutoff, require_completed=require_completed
        )
        if not is_valid:
            rejected_count += 1
            rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
            continue

        # Per-record provenance is the evidence later reconciliation and coverage
        # reporting rely on, so a record written by a known acquisition source is
        # never persisted without it. Only the writer's own source is recorded; a
        # record that already names a provider keeps that attribution unchanged.
        if isinstance(norm_item, dict) and source in _PROVENANCE_WRITER_SOURCES:
            existing_prov = norm_item.get("provider_provenance")
            if not isinstance(existing_prov, dict) or not str(existing_prov.get("provider") or "").strip():
                norm_item["provider_provenance"] = {"provider": source}

        fid = norm_item["fixture"]["id"]
        if fid in seen_ids:
            dup_count += 1
            continue

        seen_ids.add(fid)
        valid_fixtures.append((fid, norm_item))

    if not valid_fixtures:
        return {
            "total": len(fixtures),
            "valid": 0,
            "inserted": 0,
            "enriched": 0,
            "already_existing": 0,
            "conflict_only": 0,
            "ambiguous_identity": 0,
            "legacy_identity_overlap": 0,
            "duplicates_skipped": dup_count,
            "rejected_count": rejected_count,
            "rejection_reasons": rejection_reasons,
            "metadata_conflicts": {},
            "metadata_conflict_events": 0,
            "identity_resolution_duration": 0.0,
            "insert_duration": 0.0,
            "update_duration": 0.0,
            "commit_duration": 0.0,
            "db_write_duration": 0.0,
            "records_processed": 0,
            "identity_resolution_calls": 0,
            "identity_cache_hits": 0,
            "distinct_team_identities": 0,
            "insert_statements": 0,
            "insert_batches": 0,
            "update_statements": 0,
            "update_batches": 0,
            "season_read_queries": 0,
        }

    import time
    t_db_start = time.perf_counter()

    # Identity resolution is batch-scoped. The bootstrap used to perform several
    # database reads/writes for every team of every fixture, so a 380-fixture page
    # repeated the same club resolution hundreds of times. Each distinct
    # (provider, provider id/name, competition) is resolved once and reused; the
    # cache never crosses a save call, so a later batch still observes mappings
    # committed by an earlier one.
    identity_cache = {}
    identity_cache_hits = 0
    identity_resolution_calls = 0
    t_identity_start = time.perf_counter()

    def _resolve_team_identity(team_name, team_id, provider_name):
        nonlocal identity_cache_hits, identity_resolution_calls
        provider_key = str(provider_name).strip().lower()
        provider_team_key = str(team_id).strip() if team_id is not None else ""
        cache_key = (
            provider_key,
            provider_team_key,
            team_identity.normalize_team_name(team_name) if isinstance(team_name, str) else "",
            league_id,
        )
        if cache_key in identity_cache:
            identity_cache_hits += 1
            return identity_cache[cache_key]
        identity_resolution_calls += 1
        canonical_id = team_identity.bootstrap_historical_team_identity(
            team_name, provider_name, team_id, league_id=league_id
        )
        identity_cache[cache_key] = canonical_id
        return canonical_id

    resolved_fixtures = []
    for fid, item in valid_fixtures:
        record_provider = _football_provider_name(item, source)
        if str(source).strip().lower() == "mixed" and not _football_identity_allowed(record_provider):
            rejected_count += 1
            reason = "unapproved_mixed_record_provenance"
            rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
            continue
        h_id = item.get("teams", {}).get("home", {}).get("id")
        a_id = item.get("teams", {}).get("away", {}).get("id")
        h_name = item.get("teams", {}).get("home", {}).get("name", "")
        a_name = item.get("teams", {}).get("away", {}).get("name", "")
        c_home = _resolve_team_identity(h_name, h_id, record_provider)
        c_away = _resolve_team_identity(a_name, a_id, record_provider)

        if not c_home or not c_away:
            rejected_count += 1
            reason = "unresolved_canonical_team_identity"
            rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
            continue

        resolved_fixtures.append((fid, item, c_home, c_away))

    identity_resolution_duration = time.perf_counter() - t_identity_start

    conn, db_type = _connect()
    now_str = _utc_now()
    inserted_count = 0
    enriched_count = 0
    existing_unchanged = 0
    conflict_only_count = 0
    ambiguous_identity_count = 0
    legacy_overlap_count = 0
    conflict_counts = {}
    conflict_events = 0

    try:
        # Canonical logical fixture identity is (canonical home team, canonical away
        # team, UTC kickoff date). Provider-native ids differ between the approved
        # football sources, so a `(source, fixture_id)` lookup alone can neither
        # recognise an existing logical fixture acquired through another provider
        # nor prevent a second row for it. One bounded read of the competition
        # season replaces the per-provider lookup.
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT fixture_id, source, raw_json, canonical_home_id, canonical_away_id,
                           kickoff_at, status_short, home_team, away_team, home_goals, away_goals
                    FROM historical_fixtures
                    WHERE league_id = %s AND season = %s
                    """,
                    (league_id, season),
                )
                season_rows = cur.fetchall()
        else:
            season_rows = conn.execute(
                """
                SELECT fixture_id, source, raw_json, canonical_home_id, canonical_away_id,
                       kickoff_at, status_short, home_team, away_team, home_goals, away_goals
                FROM historical_fixtures
                WHERE league_id = ? AND season = ?
                """,
                (league_id, season),
            ).fetchall()

        rows_by_native_id = {}
        rows_by_identity = {}
        legacy_rows_by_identity = {}
        for row in season_rows:
            rows_by_native_id[(str(row[1]), int(row[0]))] = row
            row_provider = _football_row_provider(row)
            # Only a row owned by an approved historical provider can be the
            # target of a canonical identity match. A legacy live-provider row
            # remains addressable by its own native id only.
            if _football_identity_allowed(row_provider):
                row_identity = _football_row_identity(row)
                if row_identity is not None:
                    rows_by_identity.setdefault(row_identity, []).append(row)
            elif _football_is_legacy_provider(row_provider):
                # Evidence for database reconciliation: a retired namespace row
                # describing the same logical fixture is a cross-contract
                # duplicate that this code path must not merge.
                row_identity = _football_row_identity(row)
                if row_identity is not None:
                    legacy_rows_by_identity.setdefault(row_identity, []).append(row)

        resolved_plan = []
        seen_logical_targets = {}
        for fid, item, c_home, c_away in resolved_fixtures:
            match_row = rows_by_native_id.get((str(source), int(fid)))
            match_origin = "provider_native_id" if match_row is not None else None

            fixture_obj = item.get("fixture") if isinstance(item.get("fixture"), dict) else {}
            kickoff_date = _football_fixture_kickoff_date(fixture_obj.get("date"))
            identity = (str(c_home), str(c_away), kickoff_date) if (kickoff_date and c_home and c_away) else None

            # Cross-provider matching is a contract between approved historical
            # providers only. Any other writer (legacy api_football /
            # football_data_org, the `soccerdata` umbrella label, `mixed`,
            # `internal_db`, an unknown provider) falls back to exact
            # (source, fixture_id) idempotency and never participates in a
            # canonical identity merge.
            identity_allowed = _football_identity_allowed(_football_provider_name(item, source))

            if identity is not None and identity in legacy_rows_by_identity:
                # Reported, never merged: the approved record is persisted under
                # its own provider contract while the retired row stays intact.
                legacy_overlap_count += 1

            if match_row is None and identity is not None and identity_allowed:
                candidates = rows_by_identity.get(identity) or []
                if len(candidates) == 1:
                    match_row = candidates[0]
                    match_origin = "canonical_identity"
                elif len(candidates) > 1:
                    # Several persisted rows already describe this logical fixture.
                    # Merging into an arbitrary one or adding another row would
                    # deepen the duplication, so the record fails closed and the
                    # ambiguity is reported for reconciliation.
                    ambiguous_identity_count += 1
                    rejection_reasons["ambiguous_logical_fixture_identity"] = (
                        rejection_reasons.get("ambiguous_logical_fixture_identity", 0) + 1
                    )
                    continue

            # Two incoming records for the same logical fixture (different native
            # ids, same teams and kickoff date) are one fixture, never two rows.
            if identity is not None and identity_allowed:
                if identity in seen_logical_targets:
                    dup_count += 1
                    continue
                seen_logical_targets[identity] = (
                    ("row", str(match_row[1]), int(match_row[0]))
                    if match_row is not None
                    else ("new", identity)
                )

            resolved_plan.append((fid, item, c_home, c_away, match_row, match_origin))

        insert_targets = [
            (fid, item, c_home, c_away)
            for fid, item, c_home, c_away, match_row, _origin in resolved_plan
            if match_row is None
        ]

        insert_rows = []
        for fid, item, c_home, c_away in insert_targets:
            kickoff = str(item.get("fixture", {}).get("date", ""))
            status = item.get("fixture", {}).get("status", {}).get("short", "")
            h_id = item.get("teams", {}).get("home", {}).get("id")
            a_id = item.get("teams", {}).get("away", {}).get("id")
            h_name = item.get("teams", {}).get("home", {}).get("name", "")
            a_name = item.get("teams", {}).get("away", {}).get("name", "")
            h_goals = item.get("goals", {}).get("home")
            a_goals = item.get("goals", {}).get("away")

            insert_payload, _evidence_fields = _football_apply_provider_evidence(
                item, _football_provider_name(item, source), fid
            )
            raw_json_str = _json_dumps(insert_payload, "raw_json")
            insert_rows.append((
                fid, source, league_id, season, kickoff, status,
                h_id, a_id, c_home, c_away, h_name, a_name,
                h_goals, a_goals, raw_json_str, now_str,
            ))

        t_insert_start = time.perf_counter()
        insert_statements = len(insert_rows)
        insert_batches = 0
        if insert_rows:
            insert_batches = 1
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO historical_fixtures (
                            fixture_id, source, league_id, season, kickoff_at, status_short,
                            home_team_id, away_team_id, canonical_home_id, canonical_away_id,
                            home_team, away_team, home_goals, away_goals, raw_json, fetched_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (source, fixture_id) DO NOTHING
                        """,
                        insert_rows,
                    )
                    inserted_count += max(int(cur.rowcount or 0), 0)
            else:
                cursor = conn.executemany(
                    """
                    INSERT OR IGNORE INTO historical_fixtures (
                        fixture_id, source, league_id, season, kickoff_at, status_short,
                        home_team_id, away_team_id, canonical_home_id, canonical_away_id,
                        home_team, away_team, home_goals, away_goals, raw_json, fetched_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    insert_rows,
                )
                inserted_count += max(int(cursor.rowcount or 0), 0)
        insert_duration = time.perf_counter() - t_insert_start

        # Additive enrichment of the persisted logical fixture, addressed by the
        # row's own (source, fixture_id) so a record acquired through a different
        # provider updates the existing fixture instead of creating a duplicate.
        update_sql = (
            "UPDATE historical_fixtures SET raw_json = {p}, fetched_at = {p}, "
            "canonical_home_id = {p}, canonical_away_id = {p} "
            "WHERE source = {p} AND fixture_id = {p}"
        ).format(p="%s" if db_type == "postgres" else "?")

        update_rows = []
        for fid, item, c_home, c_away, match_row, _origin in resolved_plan:
            if match_row is None:
                continue

            row_fixture_id = int(match_row[0])
            row_source = str(match_row[1])
            raw_json_existing = match_row[2]
            existing_payload = _json_loads(raw_json_existing) if raw_json_existing else {}
            if not isinstance(existing_payload, dict):
                existing_payload = {}
            existing_payload = dict(existing_payload)

            # Seed protected values from their stored columns so a re-acquisition
            # can never make the persisted payload disagree with the row itself.
            fixture_obj = existing_payload.get("fixture")
            if not isinstance(fixture_obj, dict):
                fixture_obj = {}
                existing_payload["fixture"] = fixture_obj
            if match_row[5] and not fixture_obj.get("date"):
                fixture_obj["date"] = match_row[5]
            if match_row[6] and not (isinstance(fixture_obj.get("status"), dict) and fixture_obj["status"].get("short")):
                fixture_obj["status"] = {"short": match_row[6]}
            teams_obj = existing_payload.get("teams")
            if not isinstance(teams_obj, dict):
                teams_obj = {}
                existing_payload["teams"] = teams_obj
            for side, stored_name in (("home", match_row[7]), ("away", match_row[8])):
                side_obj = teams_obj.get(side)
                if not isinstance(side_obj, dict):
                    side_obj = {}
                    teams_obj[side] = side_obj
                if stored_name and not side_obj.get("name"):
                    side_obj["name"] = stored_name
            goals_obj = existing_payload.get("goals")
            if not isinstance(goals_obj, dict):
                goals_obj = {}
                existing_payload["goals"] = goals_obj
            if match_row[9] is not None and goals_obj.get("home") is None:
                goals_obj["home"] = match_row[9]
            if match_row[10] is not None and goals_obj.get("away") is None:
                goals_obj["away"] = match_row[10]

            incoming_provider = _football_provider_name(item, source)

            # The record owner keeps the `provider` label; a contributing provider
            # is recorded separately so cross-provider enrichment never rewrites
            # the attribution of the persisted row.
            incoming_payload = item
            incoming_provenance = item.get("provider_provenance")
            existing_provenance = existing_payload.get("provider_provenance")
            existing_owner = (
                existing_provenance.get("provider")
                if isinstance(existing_provenance, dict) and isinstance(existing_provenance.get("provider"), str)
                else None
            )
            if isinstance(incoming_provenance, dict) and existing_owner:
                incoming_payload = dict(item)
                provenance_copy = dict(incoming_provenance)
                provenance_copy["provider"] = existing_owner
                incoming_payload["provider_provenance"] = provenance_copy

            merged, added_fields, conflicts = merge_historical_fixture_metadata(existing_payload, incoming_payload)

            merged, evidence_fields = _football_apply_provider_evidence(merged, incoming_provider, fid)
            applied_fields = set(added_fields) | set(evidence_fields)

            for conflict in conflicts:
                field = conflict.get("field")
                if field:
                    conflict_counts[field] = conflict_counts.get(field, 0) + 1
                    conflict_events += 1

            canonical_home_value = match_row[3] if match_row[3] else (merged.get("canonical_home_id") or c_home)
            canonical_away_value = match_row[4] if match_row[4] else (merged.get("canonical_away_id") or c_away)

            canonical_added = False
            if not match_row[3] and c_home:
                canonical_added = True
            if not match_row[4] and c_away:
                canonical_added = True

            if not applied_fields and not canonical_added:
                # A conflict-only attempt must still leave durable, inspectable
                # evidence even though the stored values do not change. The merge
                # helper de-duplicates an identical repeat, so a retried conflict
                # is persisted once and then reported as unchanged.
                if conflicts and merged != existing_payload:
                    conflict_only_count += 1
                else:
                    existing_unchanged += 1
                    continue
            else:
                enriched_count += 1

            merged["canonical_home_id"] = canonical_home_value
            merged["canonical_away_id"] = canonical_away_value
            raw_json_str = _json_dumps(merged, "raw_json")

            update_rows.append(
                (raw_json_str, now_str, canonical_home_value, canonical_away_value, row_source, row_fixture_id)
            )

        t_update_start = time.perf_counter()
        update_statements = len(update_rows)
        update_batches = 0
        if update_rows:
            update_batches = 1
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.executemany(update_sql, update_rows)
            else:
                conn.executemany(update_sql, update_rows)
        update_duration = time.perf_counter() - t_update_start

        t_commit_start = time.perf_counter()
        conn.commit()
        commit_duration = time.perf_counter() - t_commit_start

        t_db_elapsed = time.perf_counter() - t_db_start
        return {
            "total": len(fixtures),
            "valid": len(valid_fixtures),
            "inserted": inserted_count,
            "enriched": enriched_count,
            "already_existing": existing_unchanged,
            "conflict_only": conflict_only_count,
            "ambiguous_identity": ambiguous_identity_count,
            "legacy_identity_overlap": legacy_overlap_count,
            "duplicates_skipped": dup_count,
            "rejected_count": rejected_count,
            "rejection_reasons": rejection_reasons,
            "metadata_conflicts": conflict_counts,
            "metadata_conflict_events": conflict_events,
            # Persistence timing is split so the measured write bottleneck can be
            # attributed instead of only totalled. Query/write counts are evidence
            # that batching actually reduced round trips.
            "identity_resolution_duration": round(identity_resolution_duration, 4),
            "insert_duration": round(insert_duration, 4),
            "update_duration": round(update_duration, 4),
            "commit_duration": round(commit_duration, 4),
            "db_write_duration": round(t_db_elapsed, 4),
            "records_processed": len(valid_fixtures),
            "identity_resolution_calls": identity_resolution_calls,
            "identity_cache_hits": identity_cache_hits,
            "distinct_team_identities": len(identity_cache),
            "insert_statements": insert_statements,
            "insert_batches": insert_batches,
            "update_statements": update_statements,
            "update_batches": update_batches,
            "season_read_queries": 1,
        }

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



def _historical_duplicate_candidate_predicate(db_type):
    """Return the backend-native predicate excluding annotated duplicates."""
    if db_type == "postgres":
        return (
            "LOWER(COALESCE(raw_json #>> "
            "'{reconciliation_metadata,legacy_duplicate_candidate}', 'false')) <> 'true'"
        )
    return (
        "(CASE WHEN json_valid(raw_json) THEN "
        "COALESCE(json_extract(raw_json, "
        "'$.reconciliation_metadata.legacy_duplicate_candidate'), 0) "
        "ELSE 0 END) NOT IN (1, 'true', 'True', 'TRUE')"
    )


def _historical_source_filter(sources, db_type):
    """Return an optional SQL source cohort filter and its parameters."""
    if sources is None:
        return "", []
    if isinstance(sources, str):
        candidates = [sources]
    elif isinstance(sources, (list, tuple, set, frozenset)):
        candidates = list(sources)
    else:
        raise ValueError("sources must be a string, sequence, or None")
    cleaned = []
    for source in candidates:
        text = str(source or "").strip()
        if text and text not in cleaned:
            cleaned.append(text)
    if not cleaned:
        return " AND 1 = 0", []
    placeholder = "%s" if db_type == "postgres" else "?"
    placeholders = ", ".join(placeholder for _ in cleaned)
    # `mixed` is a writer label used when several approved providers contribute
    # to one page. Admit such a row only when its record-level provider is in the
    # requested approved cohort; legacy provenance stays excluded.
    if db_type == "postgres":
        provenance_provider = "COALESCE(raw_json #>> '{provider_provenance,provider}', '')"
    else:
        provenance_provider = "COALESCE(json_extract(raw_json, '$.provider_provenance.provider'), '')"
    if db_type == "postgres":
        providers_array = (
            "COALESCE(raw_json::jsonb #> '{provider_provenance,providers}', '[]'::jsonb)"
        )
        provider_list_predicate = (
            f"EXISTS (SELECT 1 FROM jsonb_array_elements_text({providers_array}) AS jp(value) "
            f"WHERE jp.value IN ({placeholders}))"
        )
    else:
        providers_array = "COALESCE(json_extract(raw_json, '$.provider_provenance.providers'), '[]')"
        provider_list_predicate = (
            f"EXISTS (SELECT 1 FROM json_each({providers_array}) AS jp WHERE jp.value IN ({placeholders}))"
        )
    predicate = (
        f" AND (source IN ({placeholders}) OR "
        f"(source = 'mixed' AND ({provenance_provider} IN ({placeholders}) "
        f"OR {provider_list_predicate})))"
    )
    return predicate, cleaned + cleaned + cleaned


def get_historical_fixtures(
    league_id,
    season,
    include_reconciliation_candidates=False,
    sources=None,
):
    """
    Retrieve stored historical fixtures for a league and season.

    Deterministically ordered by kickoff_at ASC, fixture_id ASC.
    Reconstructs original API fixture structure from raw_json,
    attaching stored canonical_home_id and canonical_away_id.

    ``sources=None`` preserves the original all-source retrieval. Passing an
    explicit source sequence scopes the physical cohort without relabelling or
    deleting any row (used by acquisition validation to exclude legacy records).
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    conn, db_type = _connect()
    candidate_predicate = (
        ""
        if include_reconciliation_candidates
        else f" AND {_historical_duplicate_candidate_predicate(db_type)}"
    )
    source_predicate, source_params = _historical_source_filter(sources, db_type)
    query_params = [league_id, season, *source_params]

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id, source
                    FROM historical_fixtures
                    WHERE league_id = %s AND season = %s{source_predicate}{candidate_predicate}
                    ORDER BY kickoff_at ASC, fixture_id ASC
                    """,
                    tuple(query_params),
                )
                rows = cur.fetchall()
        else:
            try:
                rows = conn.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id, source
                    FROM historical_fixtures
                    WHERE league_id = ? AND season = ?{source_predicate}{candidate_predicate}
                    ORDER BY kickoff_at ASC, fixture_id ASC
                    """,
                    tuple(query_params),
                ).fetchall()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                rows = conn.execute(
                    f"""
                    SELECT raw_json, canonical_home_id, canonical_away_id, source
                    FROM historical_fixtures
                    WHERE league_id = ? AND season = ?{source_predicate}{candidate_predicate}
                    ORDER BY kickoff_at ASC, fixture_id ASC
                    """,
                    tuple(query_params),
                ).fetchall()

        fixtures = []
        for row in rows:
            payload = _json_loads(row[0])
            if isinstance(payload, dict):
                if row[1]:
                    payload["canonical_home_id"] = row[1]
                if row[2]:
                    payload["canonical_away_id"] = row[2]
                # Preserve the persisted writer label alongside the raw record.
                # `source` inside raw_json describes record ownership; the column
                # records which writer stored this row. Attribution must see both.
                if len(row) > 3 and row[3]:
                    payload["_storage_source"] = row[3]
                    payload.setdefault("source", row[3])
                fixtures.append(payload)

        return fixtures

    finally:
        conn.close()


def get_historical_fixture_count(league_id, season, sources=None):
    """
    Get the count of stored historical fixtures for a league and season.

    ``sources=None`` counts every physical row. An explicit source sequence counts
    only that approved cohort; rows are never deleted or rewritten by this filter.
    """
    league_id = _validate_positive_int(league_id, "league_id")
    season = _validate_positive_int(season, "season")

    conn, db_type = _connect()
    source_predicate, source_params = _historical_source_filter(sources, db_type)
    query_params = (league_id, season, *source_params)

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM historical_fixtures WHERE league_id = %s AND season = %s{source_predicate}",
                    query_params,
                )
                row = cur.fetchone()
                return row[0] if row else 0
        else:
            try:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM historical_fixtures WHERE league_id = ? AND season = ?{source_predicate}",
                    query_params,
                ).fetchone()
                return row[0] if row else 0
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                row = conn.execute(
                    f"SELECT COUNT(*) FROM historical_fixtures WHERE league_id = ? AND season = ?{source_predicate}",
                    query_params,
                ).fetchone()
                return row[0] if row else 0
    finally:
        conn.close()


_ENRICHMENT_STAT_COLUMNS = (
    "home_shots", "away_shots",
    "home_shots_on_target", "away_shots_on_target",
    "home_corners", "away_corners",
    "home_yellow_cards", "away_yellow_cards",
    "home_red_cards", "away_red_cards",
    "home_possession", "away_possession",
    "home_xg", "away_xg",
)


def _enrichment_number(value):
    """Return a non-negative finite number, or None. Never invent a value."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def _stat_pair(value):
    if not isinstance(value, dict):
        return (None, None)
    return (_enrichment_number(value.get("home")), _enrichment_number(value.get("away")))


def _api_stat_pair(block):
    """Normalize one API-Football team statistics block into a field map."""
    result = {}
    rows = block.get("statistics") if isinstance(block, dict) else None
    if not isinstance(rows, list):
        return result
    labels = {
        "total shots": "shots",
        "shots on goal": "shots_on_target",
        "shots on target": "shots_on_target",
        "corner kicks": "corners",
        "corners": "corners",
        "yellow cards": "yellow_cards",
        "red cards": "red_cards",
        "ball possession": "possession",
        "possession": "possession",
        "expected goals": "xG",
        "expected goals (xg)": "xG",
        "xg": "xG",
    }
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = str(row.get("type") or "").strip().lower()
        field = labels.get(label)
        number = _enrichment_number(row.get("value"))
        if field and number is not None:
            result[field] = number
    return result


def extract_historical_enrichment_statistics(item):
    """
    Extract verified numeric statistics from an enrichment payload.

    Supports the repository's dictionary statistics contract and the raw
    API-Football team-statistics list. Returns typed column values plus the
    non-empty field mask; no value is inferred from a missing field.
    """
    values = {column: None for column in _ENRICHMENT_STAT_COLUMNS}
    fields = []
    if not isinstance(item, dict):
        return values, fields

    statistics = item.get("statistics")
    home_id = (item.get("teams") or {}).get("home", {}).get("id") if isinstance(item.get("teams"), dict) else None
    away_id = (item.get("teams") or {}).get("away", {}).get("id") if isinstance(item.get("teams"), dict) else None
    home_stats = {}
    away_stats = {}
    if isinstance(statistics, list):
        for block in statistics:
            if not isinstance(block, dict):
                continue
            team_id = (block.get("team") or {}).get("id") if isinstance(block.get("team"), dict) else None
            parsed = _api_stat_pair(block)
            if team_id == home_id:
                home_stats.update(parsed)
            elif team_id == away_id:
                away_stats.update(parsed)

    if not home_stats and not away_stats and isinstance(statistics, dict):
        for field in ("shots", "shots_on_target", "corners", "possession", "xG"):
            home, away = _stat_pair(statistics.get(field))
            if field == "xG":
                field = "xG"
            home_stats[field] = home
            away_stats[field] = away
        cards = statistics.get("cards")
        if isinstance(cards, dict):
            for side, target in (("home", home_stats), ("away", away_stats)):
                side_cards = cards.get(side)
                if isinstance(side_cards, dict):
                    target["yellow_cards"] = _enrichment_number(side_cards.get("yellow"))
                    target["red_cards"] = _enrichment_number(side_cards.get("red"))
        for field in ("yellow_cards", "red_cards"):
            home, away = _stat_pair(statistics.get(field))
            if home is not None:
                home_stats[field] = home
            if away is not None:
                away_stats[field] = away

    column_map = {
        "shots": ("home_shots", "away_shots"),
        "shots_on_target": ("home_shots_on_target", "away_shots_on_target"),
        "corners": ("home_corners", "away_corners"),
        "yellow_cards": ("home_yellow_cards", "away_yellow_cards"),
        "red_cards": ("home_red_cards", "away_red_cards"),
        "possession": ("home_possession", "away_possession"),
        "xG": ("home_xg", "away_xg"),
    }
    for field, (home_col, away_col) in column_map.items():
        home = home_stats.get(field)
        away = away_stats.get(field)
        if home is not None and away is not None:
            values[home_col] = home
            values[away_col] = away
            fields.append("xG" if field == "xG" else field)
    if (
        values["home_yellow_cards"] is not None
        and values["away_yellow_cards"] is not None
        and values["home_red_cards"] is not None
        and values["away_red_cards"] is not None
    ):
        fields.append("cards")
    return values, sorted(set(fields))


def _restore_typed_enrichment_statistics(payload, typed_values):
    """Fill missing statistics from typed columns without replacing provider data."""
    if not isinstance(payload, dict):
        return payload
    stats = payload.get("statistics")
    stats_is_dict = isinstance(stats, dict)
    if not stats_is_dict and stats is not None:
        # Keep the provider-native list intact; expose the reconstructed values
        # separately rather than rewriting the raw payload.
        typed_stats = {}
        target = typed_stats
    else:
        target = stats if stats_is_dict else {}
        typed_stats = None
    pairs = {
        "shots": ("home_shots", "away_shots"),
        "shots_on_target": ("home_shots_on_target", "away_shots_on_target"),
        "corners": ("home_corners", "away_corners"),
        "possession": ("home_possession", "away_possession"),
        "xG": ("home_xg", "away_xg"),
    }
    for field, (home_col, away_col) in pairs.items():
        home = typed_values.get(home_col)
        away = typed_values.get(away_col)
        if home is not None and away is not None and target.get(field) is None:
            target[field] = {"home": home, "away": away}
    yellow = (typed_values.get("home_yellow_cards"), typed_values.get("away_yellow_cards"))
    red = (typed_values.get("home_red_cards"), typed_values.get("away_red_cards"))
    if all(value is not None for value in yellow + red):
        if target.get("yellow_cards") is None:
            target["yellow_cards"] = {"home": yellow[0], "away": yellow[1]}
        if target.get("red_cards") is None:
            target["red_cards"] = {"home": red[0], "away": red[1]}
        if target.get("cards") is None:
            target["cards"] = {
                "home": {"yellow": yellow[0], "red": red[0]},
                "away": {"yellow": yellow[1], "red": red[1]},
            }
    if typed_stats is not None:
        payload["statistics_typed"] = typed_stats
    elif not isinstance(payload.get("statistics"), dict):
        payload["statistics"] = target
    return payload


def save_historical_enrichment(enriched_fixtures, source="api_football"):
    """
    Save verified historical fixture enrichment into persistent storage.

    Row count alone is never evidence of statistical completeness. The typed
    columns and field mask make the usable values explicit, and an existing
    verified value is retained when a later provider supplies only a partial or
    empty payload.
    """
    valid_sources = (
        "api_football", "football_data_org", "football_data_csv",
        "soccerdata", "reconciled", "espn_soccer_summary",
    )
    source_str = str(source).strip().lower()
    if source_str not in valid_sources:
        logger.warning(f"Unrecognized enrichment source '{source}', proceeding with storage insertion.")
    if isinstance(enriched_fixtures, dict):
        items = list(enriched_fixtures.values())
    elif isinstance(enriched_fixtures, (list, tuple)):
        items = list(enriched_fixtures)
    else:
        raise ValueError("enriched_fixtures must be a dict or list.")

    valid_items = []
    seen_ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        fid = item.get("fixture", {}).get("id")
        if fid is None:
            continue
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            continue
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        valid_items.append((fid, item))

    if not valid_items:
        return 0

    conn, db_type = _connect()
    now_str = _utc_now()
    written_count = 0
    stat_columns_sql = ", ".join(_ENRICHMENT_STAT_COLUMNS)
    update_stat_sql = ", ".join(
        f"{column} = COALESCE(EXCLUDED.{column}, historical_fixture_enrichment.{column})"
        for column in _ENRICHMENT_STAT_COLUMNS
    )

    try:
        clean_ids = [fid for fid, _ in valid_items]
        existing_payloads = {}
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT fixture_id, raw_json FROM historical_fixture_enrichment WHERE source = %s AND fixture_id = ANY(%s)",
                    (source, clean_ids),
                )
                for r_fid, r_raw in cur.fetchall():
                    existing_payloads[r_fid] = _json_loads(r_raw)
        else:
            placeholders = ",".join(["?"] * len(clean_ids))
            rows = conn.execute(
                f"SELECT fixture_id, raw_json FROM historical_fixture_enrichment WHERE source = ? AND fixture_id IN ({placeholders})",
                [source] + clean_ids,
            ).fetchall()
            for r_fid, r_raw in rows:
                existing_payloads[r_fid] = _json_loads(r_raw)

        for fid, item in valid_items:
            previous = existing_payloads.get(fid)
            payload = item
            if isinstance(previous, dict):
                new_values, new_fields = extract_historical_enrichment_statistics(item)
                old_values, _ = extract_historical_enrichment_statistics(previous)
                same_verified_values = bool(new_fields) and all(
                    new_values.get(column) is None
                    or new_values.get(column) == old_values.get(column)
                    for column in _ENRICHMENT_STAT_COLUMNS
                )
                if same_verified_values:
                    payload = previous
                elif new_fields:
                    # A same-source refresh carries the authoritative values for
                    # the fields it includes; previous fields only fill gaps.
                    payload, _, _ = merge_historical_fixture_metadata(item, previous)
                else:
                    # An empty/partial refresh must not erase a richer payload.
                    payload, _, _ = merge_historical_fixture_metadata(previous, item)
            values, fields = extract_historical_enrichment_statistics(payload)
            provider_version = None
            provenance = payload.get("provider_provenance") if isinstance(payload.get("provider_provenance"), dict) else {}
            provider_version = provenance.get("provider_version") or payload.get("provider_version") or source
            raw_json_str = _json_dumps(payload, "raw_json")
            field_mask = ",".join(fields) or None
            params = [fid, raw_json_str, now_str, source] + [
                values.get(column) for column in _ENRICHMENT_STAT_COLUMNS
            ] + [field_mask, provider_version]
            is_changed = previous is None or previous != payload
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO historical_fixture_enrichment (
                            fixture_id, raw_json, fetched_at, source, {stat_columns_sql}, field_mask, provider_version
                        ) VALUES (%s, %s, %s, %s, {', '.join(['%s'] * len(_ENRICHMENT_STAT_COLUMNS))}, %s, %s)
                        ON CONFLICT (source, fixture_id) DO UPDATE SET
                            raw_json = EXCLUDED.raw_json,
                            fetched_at = EXCLUDED.fetched_at,
                            {update_stat_sql},
                            field_mask = COALESCE(EXCLUDED.field_mask, historical_fixture_enrichment.field_mask),
                            provider_version = COALESCE(EXCLUDED.provider_version, historical_fixture_enrichment.provider_version)
                        """,
                        tuple(params),
                    )
            else:
                conn.execute(
                    f"""
                    INSERT INTO historical_fixture_enrichment (
                        fixture_id, raw_json, fetched_at, source, {stat_columns_sql}, field_mask, provider_version
                    ) VALUES (?, ?, ?, ?, {', '.join(['?'] * len(_ENRICHMENT_STAT_COLUMNS))}, ?, ?)
                    ON CONFLICT(source, fixture_id) DO UPDATE SET
                        raw_json = excluded.raw_json,
                        fetched_at = excluded.fetched_at,
                        {update_stat_sql.replace('EXCLUDED.', 'excluded.').replace('historical_fixture_enrichment.', '')},
                        field_mask = COALESCE(excluded.field_mask, historical_fixture_enrichment.field_mask),
                        provider_version = COALESCE(excluded.provider_version, historical_fixture_enrichment.provider_version)
                    """,
                    tuple(params),
                )
            if is_changed:
                written_count += 1
        conn.commit()
        return written_count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Operation Request / Durable Job Storage
# ----------------------------------------------------------------------


def save_operation_request(
    request_id,
    chat_id,
    operation,
    telegram_update_id=None,
    sport=None,
    parameters=None,
    status="QUEUED",
    github_run_id=None,
    error_code=None,
    error_message=None,
    result_summary=None,
):
    """
    Save an operation request record atomically.

    Handles duplicate telegram_update_id gracefully via ON CONFLICT DO NOTHING,
    preserving original request and returning the existing request_id.
    """
    request_id = _validate_text(request_id, "request_id")
    chat_id = str(chat_id)
    operation = _validate_text(operation, "operation").lower()
    status = _validate_text(status, "status").upper()
    if status not in ("QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"):
        status = "QUEUED"

    update_id_str = str(telegram_update_id).strip() if telegram_update_id is not None and str(telegram_update_id).strip() != "" else None

    # Check if duplicate update_id already exists to preserve original request
    if update_id_str:
        existing = get_operation_request_by_update_id(update_id_str)
        if existing:
            return existing["request_id"]

    created_at = _utc_now()
    started_at = created_at if status == "RUNNING" else None
    completed_at = created_at if status in ("COMPLETED", "FAILED", "CANCELLED") else None

    params_json = _json_dumps(parameters, "parameters") if parameters is not None else None
    summary_json = _json_dumps(result_summary, "result_summary") if result_summary is not None else None

    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if update_id_str:
                    cur.execute(
                        """
                        INSERT INTO operation_requests (
                            request_id, telegram_update_id, chat_id, operation, sport,
                            parameters_json, status, github_run_id, created_at, started_at,
                            completed_at, error_code, error_message, result_summary_json
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (telegram_update_id) WHERE telegram_update_id IS NOT NULL DO NOTHING
                        """,
                        (
                            request_id,
                            update_id_str,
                            chat_id,
                            operation,
                            sport.lower() if isinstance(sport, str) else None,
                            params_json,
                            status,
                            str(github_run_id) if github_run_id is not None else None,
                            created_at,
                            started_at,
                            completed_at,
                            error_code,
                            error_message,
                            summary_json,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO operation_requests (
                            request_id, telegram_update_id, chat_id, operation, sport,
                            parameters_json, status, github_run_id, created_at, started_at,
                            completed_at, error_code, error_message, result_summary_json
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (request_id) DO NOTHING
                        """,
                        (
                            request_id,
                            None,
                            chat_id,
                            operation,
                            sport.lower() if isinstance(sport, str) else None,
                            params_json,
                            status,
                            str(github_run_id) if github_run_id is not None else None,
                            created_at,
                            started_at,
                            completed_at,
                            error_code,
                            error_message,
                            summary_json,
                        ),
                    )
            conn.commit()
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO operation_requests (
                    request_id, telegram_update_id, chat_id, operation, sport,
                    parameters_json, status, github_run_id, created_at, started_at,
                    completed_at, error_code, error_message, result_summary_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    update_id_str,
                    chat_id,
                    operation,
                    sport.lower() if isinstance(sport, str) else None,
                    params_json,
                    status,
                    str(github_run_id) if github_run_id is not None else None,
                    created_at,
                    started_at,
                    completed_at,
                    error_code,
                    error_message,
                    summary_json,
                ),
            )
            conn.commit()

        if update_id_str:
            found = get_operation_request_by_update_id(update_id_str)
            if found:
                return found["request_id"]

        return request_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_operation_request(
    request_id,
    status=None,
    github_run_id=None,
    error_code=None,
    error_message=None,
    result_summary=None,
):
    """Update an existing operation request state."""
    request_id = _validate_text(request_id, "request_id")
    conn, db_type = _connect()

    try:
        now_str = _utc_now()
        existing = get_operation_request(request_id)
        if not existing:
            return False

        new_status = (status.upper() if isinstance(status, str) else existing["status"])
        started_at = existing["started_at"]
        completed_at = existing["completed_at"]

        if new_status == "RUNNING" and not started_at:
            started_at = now_str
        elif new_status in ("COMPLETED", "FAILED", "CANCELLED") and not completed_at:
            completed_at = now_str

        gh_run_id = str(github_run_id) if github_run_id is not None else existing["github_run_id"]
        err_code = error_code if error_code is not None else existing["error_code"]
        err_msg = error_message if error_message is not None else existing["error_message"]
        res_summary = result_summary if result_summary is not None else existing["result_summary"]
        summary_json = _json_dumps(res_summary, "result_summary") if res_summary is not None else None

        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE operation_requests
                    SET status = %s,
                        github_run_id = %s,
                        started_at = %s,
                        completed_at = %s,
                        error_code = %s,
                        error_message = %s,
                        result_summary_json = %s
                    WHERE request_id = %s
                    """,
                    (new_status, gh_run_id, started_at, completed_at, err_code, err_msg, summary_json, request_id),
                )
            conn.commit()
        else:
            conn.execute(
                """
                UPDATE operation_requests
                SET status = ?,
                    github_run_id = ?,
                    started_at = ?,
                    completed_at = ?,
                    error_code = ?,
                    error_message = ?,
                    result_summary_json = ?
                WHERE request_id = ?
                """,
                (new_status, gh_run_id, started_at, completed_at, err_code, err_msg, summary_json, request_id),
            )
            conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row_to_operation_request(row):
    if not row:
        return None
    return {
        "request_id": row[0],
        "telegram_update_id": row[1],
        "chat_id": row[2],
        "operation": row[3],
        "sport": row[4],
        "parameters": _json_loads(row[5]),
        "status": row[6],
        "github_run_id": row[7],
        "created_at": row[8],
        "started_at": row[9],
        "completed_at": row[10],
        "error_code": row[11],
        "error_message": row[12],
        "result_summary": _json_loads(row[13]),
    }


def get_operation_request(request_id):
    """Retrieve an operation request by request_id. DB errors propagate directly."""
    request_id = _validate_text(request_id, "request_id")
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT request_id, telegram_update_id, chat_id, operation, sport,
                           parameters_json, status, github_run_id, created_at, started_at,
                           completed_at, error_code, error_message, result_summary_json
                    FROM operation_requests
                    WHERE request_id = %s
                    """,
                    (request_id,),
                )
                row = cur.fetchone()
        else:
            row = conn.execute(
                """
                SELECT request_id, telegram_update_id, chat_id, operation, sport,
                       parameters_json, status, github_run_id, created_at, started_at,
                       completed_at, error_code, error_message, result_summary_json
                FROM operation_requests
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()

        return _row_to_operation_request(row)
    finally:
        conn.close()


def get_latest_operation_request(operation="backtest"):
    """Retrieve the latest operation request for a given operation type."""
    operation = _validate_text(operation, "operation").lower()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT request_id, telegram_update_id, chat_id, operation, sport,
                           parameters_json, status, github_run_id, created_at, started_at,
                           completed_at, error_code, error_message, result_summary_json
                    FROM operation_requests
                    WHERE operation = %s
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (operation,),
                )
                row = cur.fetchone()
        else:
            row = conn.execute(
                """
                SELECT request_id, telegram_update_id, chat_id, operation, sport,
                       parameters_json, status, github_run_id, created_at, started_at,
                       completed_at, error_code, error_message, result_summary_json
                FROM operation_requests
                WHERE operation = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (operation,),
            ).fetchone()

        return _row_to_operation_request(row)
    finally:
        conn.close()


def get_operation_request_by_update_id(telegram_update_id):
    """Retrieve an operation request by telegram_update_id for update idempotency. DB errors propagate directly."""
    if telegram_update_id is None or str(telegram_update_id).strip() == "":
        return None

    update_id_str = str(telegram_update_id).strip()
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT request_id, telegram_update_id, chat_id, operation, sport,
                           parameters_json, status, github_run_id, created_at, started_at,
                           completed_at, error_code, error_message, result_summary_json
                    FROM operation_requests
                    WHERE telegram_update_id = %s
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (update_id_str,),
                )
                row = cur.fetchone()
        else:
            row = conn.execute(
                """
                SELECT request_id, telegram_update_id, chat_id, operation, sport,
                       parameters_json, status, github_run_id, created_at, started_at,
                       completed_at, error_code, error_message, result_summary_json
                FROM operation_requests
                WHERE telegram_update_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (update_id_str,),
            ).fetchone()

        return _row_to_operation_request(row)
    finally:
        conn.close()


def get_recent_operation_logs(limit=10, chat_id=None):
    """Fetch concise recent activity log for /logs operation."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if chat_id:
                    cur.execute(
                        """
                        SELECT created_at, operation, status, request_id, result_summary_json, error_message
                        FROM operation_requests
                        WHERE chat_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (str(chat_id), limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT created_at, operation, status, request_id, result_summary_json, error_message
                        FROM operation_requests
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
        else:
            if chat_id:
                rows = conn.execute(
                    """
                    SELECT created_at, operation, status, request_id, result_summary_json, error_message
                    FROM operation_requests
                    WHERE chat_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (str(chat_id), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT created_at, operation, status, request_id, result_summary_json, error_message
                    FROM operation_requests
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        logs = []
        for r in rows:
            created_at, op, st, req_id, summary_raw, err_msg = r
            summary = _json_loads(summary_raw)
            msg = err_msg if st == "FAILED" else (summary.get("message") if isinstance(summary, dict) and "message" in summary else f"Operation {op} {st.lower()}")
            logs.append({
                "timestamp": created_at,
                "operation": op,
                "status": st,
                "request_id": req_id,
                "message": msg or "N/A",
            })
        return logs
    except Exception:
        return []
    finally:
        conn.close()


def get_recent_operation_errors(limit=10, chat_id=None):
    """Fetch recent operational errors for /errors operation, scoped to chat_id if provided."""
    conn, db_type = _connect()

    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                if chat_id:
                    cur.execute(
                        """
                        SELECT completed_at, operation, request_id, error_code, error_message, github_run_id
                        FROM operation_requests
                        WHERE (status = 'FAILED' OR error_message IS NOT NULL) AND chat_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (str(chat_id), limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT completed_at, operation, request_id, error_code, error_message, github_run_id
                        FROM operation_requests
                        WHERE status = 'FAILED' OR error_message IS NOT NULL
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
        else:
            if chat_id:
                rows = conn.execute(
                    """
                    SELECT completed_at, operation, request_id, error_code, error_message, github_run_id
                    FROM operation_requests
                    WHERE (status = 'FAILED' OR error_message IS NOT NULL) AND chat_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (str(chat_id), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT completed_at, operation, request_id, error_code, error_message, github_run_id
                    FROM operation_requests
                    WHERE status = 'FAILED' OR error_message IS NOT NULL
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        errors = []
        for r in rows:
            ts, op, req_id, code, msg, gh_run = r
            errors.append({
                "timestamp": ts,
                "operation": op,
                "request_id": req_id,
                "error_category": code or "OPERATIONAL_ERROR",
                "message": msg or "Unknown error",
                "github_run_id": gh_run,
            })
        return errors
    finally:
        conn.close()


def get_historical_enrichment(fixture_ids, source=None):
    """
    Retrieve stored historical fixture enrichment records for given fixture IDs.

    If source is None (default), queries all sources ('reconciled', 'api_football', 'football_data_org', 'soccerdata')
    and resolves conflicts per fixture using priority order:
    reconciled > api_football > football_data_org > soccerdata.

    If source is specified (e.g., source='api_football'), filters strictly by that source.

    Returns dict mapping fixture_id (int) -> enriched fixture dict.
    """
    if not isinstance(fixture_ids, (list, tuple, set)):
        raise ValueError("fixture_ids must be a list, tuple, or set.")

    clean_ids = []
    for fid in fixture_ids:
        if fid in (None, ""):
            continue
        try:
            num = int(fid)
            if num > 0:
                clean_ids.append(num)
        except (TypeError, ValueError):
            continue

    clean_ids = list(set(clean_ids))
    if not clean_ids:
        return {}

    conn, db_type = _connect()

    priority_map = {
        "reconciled": 0,
        "api_football": 1,
        "football_data_org": 2,
        "football_data_csv": 3,
        "soccerdata": 4,
    }

    try:
        enriched_map = {}
        best_priority = {}  # fid -> priority int

        if db_type == "postgres":
            with conn.cursor() as cur:
                if source is not None:
                    cur.execute(
                        """
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE source = %s AND fixture_id = ANY(%s)
                        """,
                        (str(source).strip().lower(), clean_ids),
                    )
                else:
                    cur.execute(
                        """
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE fixture_id = ANY(%s)
                        """,
                        (clean_ids,),
                    )
                rows = cur.fetchall()
        else:
            try:
                placeholders = ",".join(["?"] * len(clean_ids))
                if source is not None:
                    query_params = [str(source).strip().lower()] + clean_ids
                    rows = conn.execute(
                        f"""
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE source = ? AND fixture_id IN ({placeholders})
                        """,
                        query_params,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE fixture_id IN ({placeholders})
                        """,
                        clean_ids,
                    ).fetchall()
            except sqlite3.OperationalError:
                conn.close()
                init_db()
                conn, _ = _connect()
                placeholders = ",".join(["?"] * len(clean_ids))
                if source is not None:
                    query_params = [str(source).strip().lower()] + clean_ids
                    rows = conn.execute(
                        f"""
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE source = ? AND fixture_id IN ({placeholders})
                        """,
                        query_params,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT fixture_id, raw_json, source, home_shots, away_shots, home_shots_on_target, away_shots_on_target, home_corners, away_corners, home_yellow_cards, away_yellow_cards, home_red_cards, away_red_cards, home_possession, away_possession, home_xg, away_xg, field_mask, provider_version
                        FROM historical_fixture_enrichment
                        WHERE fixture_id IN ({placeholders})
                        """,
                        clean_ids,
                    ).fetchall()

        for row in rows:
            fid, raw, rec_source = row[0], row[1], row[2]
            payload = _json_loads(raw)
            if not isinstance(payload, dict):
                continue
            typed_values = dict(zip(_ENRICHMENT_STAT_COLUMNS, row[3:17]))
            payload = _restore_typed_enrichment_statistics(payload, typed_values)
            if row[17]:
                payload["enrichment_field_mask"] = row[17]
            if row[18]:
                payload["enrichment_provider_version"] = row[18]

            num_fid = int(fid)
            prio = priority_map.get(str(rec_source).strip().lower(), 99)

            if num_fid not in enriched_map or prio < best_priority.get(num_fid, 999):
                enriched_map[num_fid] = payload
                best_priority[num_fid] = prio

        return enriched_map

    finally:
        conn.close()
# ---------------------------------------------------------------------------
# Phase 2: immutable prediction cycles and verified live results
# ---------------------------------------------------------------------------

def _snapshot_id_by_key(conn, db_type, key):
    ph = "%s" if db_type == "postgres" else "?"
    sql = f"SELECT id FROM prediction_snapshots WHERE idempotency_key = {ph}"
    if db_type == "postgres":
        with conn.cursor() as cur:
            cur.execute(sql, (key,))
            row = cur.fetchone()
        return row[0] if row else None
    row = conn.execute(sql, (key,)).fetchone()
    return row[0] if row else None


def prediction_snapshot_id_for_key(key):
    """Existing immutable snapshot id for an idempotency key, or ``None``.

    Used by the lifecycle refresh path to tell two states apart that both carry
    the same stored cycle key: "this generation was already persisted" (reuse
    it) and "the claim survived but its snapshot did not" (recover it).
    """
    if not isinstance(key, str) or not key.strip():
        return None
    import lifecycle_storage

    lifecycle_storage.ensure_schema()
    conn, db_type = _connect()
    try:
        return _snapshot_id_by_key(conn, db_type, key)
    finally:
        conn.close()


def save_prediction_snapshot_cycle(params):
    """
    Persist one immutable prediction cycle.

    The idempotency key is unique, so a retry with the same key returns the
    existing snapshot id instead of inserting a duplicate. The actual
    model-input payload is stored alongside the prediction and is never
    updated afterwards.
    """
    import lifecycle_storage

    key = params.get("idempotency_key")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("An idempotency_key is required for cycle-based prediction snapshots.")

    lifecycle_storage.ensure_schema()

    fixture_id = _validate_positive_int(params.get("fixture_id"), "fixture_id")
    now_str = _utc_now()
    prediction_timestamp = params.get("prediction_timestamp") or now_str
    sport = _validate_text(params.get("sport") or "football", "sport").lower()
    league_id = _validate_optional_positive_int(params.get("league_id"), "league_id")
    season = _validate_optional_positive_int(params.get("season"), "season")
    rec = params.get("prediction_record") if isinstance(params.get("prediction_record"), dict) else {}

    model_version = params.get("model_version") or rec.get("model_version") or getattr(config, "MODEL_VERSION", "v3.0.0")
    feature_version = params.get("feature_version") or rec.get("feature_version") or getattr(config, "FEATURE_VERSION", "v3.0.0")
    calibration_version = params.get("calibration_version") or rec.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    quality_gate = params.get("quality_gate") or rec.get("quality_gate") or "PASS"
    reason_codes = params.get("reason_codes") if params.get("reason_codes") is not None else rec.get("reason_codes", [])
    edge = params.get("edge") if params.get("edge") is not None else rec.get("edge")
    ev = params.get("ev") if params.get("ev") is not None else rec.get("ev")
    uncertainty_state = params.get("uncertainty_state") or (
        rec.get("uncertainty", {}).get("state") if isinstance(rec.get("uncertainty"), dict) else None
    )

    markets_data = params.get("markets") or rec.get("markets") or rec.get("raw_probabilities") or {}
    model_inputs = params.get("model_inputs")
    if model_inputs is None:
        model_inputs = rec.get("model_inputs")

    features_data = params.get("features")
    if features_data is None:
        if isinstance(model_inputs, dict) and "features" in model_inputs:
            features_data = model_inputs.get("features")
        elif rec.get("feature_snapshot"):
            features_data = rec.get("feature_snapshot")

    markets_json_str = _json_dumps(markets_data, "markets")
    features_json_str = _json_dumps(features_data, "features") if features_data is not None else None
    model_inputs_json_str = _json_dumps(model_inputs, "model_inputs") if model_inputs is not None else None
    market_selection = params.get("market_selection")
    if market_selection is None and isinstance(rec.get("market_selection"), dict):
        market_selection = rec.get("market_selection")
    confidence_payload = (
        params.get("confidence") if params.get("confidence") is not None else rec.get("confidence")
    )
    confidence_payload = _with_market_selection(confidence_payload, market_selection)
    confidence_json_str = (
        _json_dumps(confidence_payload, "confidence") if confidence_payload is not None else None
    )
    reasons_json_str = _json_dumps(reason_codes, "reason_codes") if reason_codes is not None else None
    odds_json_str = (
        _json_dumps(params.get("odds_comparison"), "odds_comparison")
        if params.get("odds_comparison") is not None
        else None
    )

    lifecycle_id = params.get("lifecycle_id")

    values = (
        fixture_id,
        prediction_timestamp,
        params.get("kickoff_at"),
        sport,
        league_id,
        season,
        params.get("canonical_home_id"),
        params.get("canonical_away_id"),
        params.get("home_team"),
        params.get("away_team"),
        params.get("prediction_context") or "PRE_MATCH",
        model_version,
        feature_version,
        calibration_version,
        params.get("data_cutoff_timestamp"),
        markets_json_str,
        features_json_str,
        confidence_json_str,
        quality_gate,
        reasons_json_str,
        odds_json_str,
        edge,
        ev,
        uncertainty_state,
        now_str,
        key,
        lifecycle_id,
        model_inputs_json_str,
    )

    columns = (
        "fixture_id, prediction_timestamp, kickoff_at, sport, league_id, season, "
        "canonical_home_id, canonical_away_id, home_team, away_team, prediction_context, "
        "model_version, feature_version, calibration_version, data_cutoff_timestamp, "
        "markets_json, features_json, confidence_json, quality_gate, reason_codes_json, "
        "odds_comparison_json, edge, ev, uncertainty_state, created_at, "
        "idempotency_key, lifecycle_id, model_inputs_json"
    )

    conn, db_type = _connect()
    try:
        if key and db_type == "postgres":
            # The reviewed migration defines a unique index on idempotency_key,
            # but that index is silently a no-op wherever an older non-unique
            # index with the same name already exists: ``CREATE UNIQUE INDEX IF
            # NOT EXISTS`` does nothing when the name is taken. Snapshot
            # idempotency must therefore not depend on it. Serialise the
            # check-then-insert on the key itself so two workers can never both
            # insert the same prediction cycle.
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (key,),
                )
        if key:
            existing = _snapshot_id_by_key(conn, db_type, key)
            if existing is not None:
                return existing

        if db_type == "postgres":
            placeholders = ", ".join(["%s"] * len(values))
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO prediction_snapshots ({columns}) VALUES ({placeholders}) RETURNING id",
                    values,
                )
                row = cur.fetchone()
                snapshot_id = row[0] if row else None
            conn.commit()
        else:
            placeholders = ", ".join(["?"] * len(values))
            cur = conn.execute(
                f"INSERT INTO prediction_snapshots ({columns}) VALUES ({placeholders})",
                values,
            )
            snapshot_id = cur.lastrowid
            conn.commit()
        return snapshot_id
    except Exception:
        conn.rollback()
        if key:
            try:
                existing = _snapshot_id_by_key(conn, db_type, key)
            except Exception:
                existing = None
            if existing is not None:
                return existing
        raise
    finally:
        conn.close()


def save_verified_live_result(*, lifecycle_id, sport, fixture, evidence, source=None):
    """
    Narrow persistence operation for a tracked, verified final result.

    This is the only agent path allowed to add a completed match to historical
    knowledge. It requires a tracked lifecycle record in a verified stage, a
    resolved competition identity and explicit final-result evidence. It is
    idempotent through the existing storage integrity checks and refuses
    conflicting results instead of overwriting them.
    """
    import lifecycle_storage

    if not isinstance(fixture, dict):
        return {"saved": False, "reason": "invalid_fixture_payload"}
    if not isinstance(evidence, dict) or not evidence.get("status"):
        return {"saved": False, "reason": "missing_result_evidence"}

    # Independent evidence validation: never rely on the caller's stage alone.
    from historical_match_policy import (
        get_basketball_match_points,
        get_football_match_goals,
        get_status_short,
        is_finished_match,
    )

    sport_clean = str(sport).lower()
    status = get_status_short(fixture, sport=sport_clean)
    if not status or status != str(evidence.get("status")):
        return {"saved": False, "reason": "evidence_status_mismatch"}
    if not is_finished_match(fixture, sport=sport_clean):
        return {"saved": False, "reason": "result_not_final"}

    if sport_clean == "football":
        payload_fixture_id = (fixture.get("fixture") or {}).get("id")
        if get_football_match_goals(fixture) is None:
            return {"saved": False, "reason": "missing_final_goals"}
    else:
        payload_fixture_id = fixture.get("id")
        if get_basketball_match_points(fixture) is None:
            return {"saved": False, "reason": "missing_final_points"}

    row = lifecycle_storage.get_lifecycle(lifecycle_id)
    if row is None:
        return {"saved": False, "reason": "untracked_lifecycle"}
    if str(row.get("sport")) != str(sport).lower():
        return {"saved": False, "reason": "sport_mismatch"}
    if row.get("stage") not in ("FINAL_RESULT_VERIFIED", "PREDICTION_GRADED", "HISTORICAL_RECORD_UPDATED"):
        return {"saved": False, "reason": "lifecycle_not_verified"}
    if str(payload_fixture_id) != str(row.get("provider_fixture_id")):
        return {"saved": False, "reason": "fixture_identity_mismatch"}

    teams = fixture.get("teams") or {}
    home_payload_id = (teams.get("home") or {}).get("id")
    away_payload_id = (teams.get("away") or {}).get("id")
    if evidence.get("home_id") is not None and str(evidence.get("home_id")) != str(home_payload_id):
        return {"saved": False, "reason": "home_identity_mismatch"}
    if evidence.get("away_id") is not None and str(evidence.get("away_id")) != str(away_payload_id):
        return {"saved": False, "reason": "away_identity_mismatch"}

    league = fixture.get("league") or {}
    league_id = league.get("id") or row.get("league_id")
    season = league.get("season") or row.get("season")
    if not league_id or not season:
        return {"saved": False, "reason": "missing_competition_identity"}

    authorised = set(getattr(config, "ALLOWED_LEAGUE_IDS", [])) | set(getattr(config, "ALLOWED_BASKETBALL_LEAGUE_IDS", []))
    if authorised and int(league_id) not in authorised:
        return {"saved": False, "reason": "competition_not_authorised"}

    provider = source or row.get("provider") or ("api_football" if sport == "football" else "api_basketball")
    if str(sport).lower() == "football":
        result = save_historical_fixtures([fixture], league_id, season, source=provider, require_completed=True)
    else:
        result = save_historical_basketball_games([fixture], league_id, season, source=provider, require_completed=True)

    if not isinstance(result, dict):
        return {"saved": False, "reason": "unexpected_storage_result"}

    conflicts = result.get("metadata_conflicts") or {}
    if result.get("rejected_count") or conflicts:
        return {"saved": False, "reason": "conflicting_or_rejected_result", "detail": result}

    return {
        "saved": True,
        "provider": provider,
        "inserted": result.get("inserted"),
        "evidence_retrieved_at": evidence.get("retrieved_at"),
    }
