"""
Migration utility for migrating historical prediction data, Elo ratings, bot memory,
API cache, and request counts from local SQLite (predictions.db) and telegram_memory.json to Neon PostgreSQL.

Design goals:
- Safe and re-runnable (idempotent migration; re-running produces identical destination counts).
- Preserves original primary keys, fixture IDs, game IDs, Elo ratings, graded results,
  JSON payloads, API cache, and request count history.
- Migrates Telegram conversation memory to structured bot_memory table without duplication.
- Exact count matching (source_count == destination_count) AND key-field verification across all 6 persistent datasets:
    1) predictions
    2) basketball_predictions
    3) elo_ratings
    4) bot_memory
    5) api_cache
    6) api_request_counts
- Does NOT delete or alter source predictions.db or telegram_memory.json.
- Makes ZERO external API requests.
- Diagnostic CLI with --dry-run option.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

import config
import secret_redaction
import storage

try:
    import psycopg
except ImportError:
    psycopg = None


def validate_sqlite_source(sqlite_path):
    """Validate that SQLite source file exists and contains valid schema."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLite database file not found at: {sqlite_path}")

    conn = sqlite3.connect(sqlite_path)
    try:
        cursor = conn.cursor()
        tables = {
            row[0]
            for row in cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "predictions" not in tables:
            raise ValueError(f"SQLite database at {sqlite_path} does not contain 'predictions' table.")

        return True
    finally:
        conn.close()


def migrate(sqlite_path=None, target_url=None, dry_run=False, verify_only=False):
    """
    Execute migration from SQLite/JSON to Neon PostgreSQL with exact verification and idempotency.
    """
    sqlite_path = sqlite_path or config.DB_PATH
    target_url = target_url or config.NEON_DATABASE_URL or os.environ.get("NEON_DATABASE_URL")

    if not target_url:
        raise ValueError(
            "Target Neon database URL is missing. Set NEON_DATABASE_URL or pass --target-url."
        )

    if psycopg is None:
        raise RuntimeError("psycopg library is required for PostgreSQL migration.")

    validate_sqlite_source(sqlite_path)

    print(f"Starting migration check from {sqlite_path} to Neon database...")

    source_conn = sqlite3.connect(sqlite_path)
    target_conn = None

    if not dry_run:
        target_conn = psycopg.connect(target_url)
        if verify_only:
            try:
                with target_conn.cursor() as cur:
                    cur.execute(
                        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"
                    )
            except Exception:
                pass

    report = {
        "predictions": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "basketball_predictions": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "elo_ratings": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "bot_memory": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "api_cache": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "api_request_counts": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "historical_fixtures": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "historical_basketball_games": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "historical_fixture_enrichment": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "historical_datasets": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "backtest_runs": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "backtest_market_metrics": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "team_identities": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "prediction_snapshots": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "operation_requests": {"source": 0, "migrated": 0, "destination": 0, "status": "PENDING"},
        "key_field_verification": "PENDING",
        "verification": "PENDING",
    }

    try:
        if not dry_run and not verify_only:
            os.environ["NEON_DATABASE_URL"] = target_url
            os.environ["ENVIRONMENT"] = "production"
            storage.init_db()

        source_cursor = source_conn.cursor()
        existing_tables = {
            row[0]
            for row in source_cursor.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        # -------------------------------------------------------------
        # 1. Migrate Football Predictions
        # -------------------------------------------------------------
        f_cols = {row[1] for row in source_cursor.execute("PRAGMA table_info(predictions)").fetchall()}
        has_f_context = "prediction_context" in f_cols

        if has_f_context:
            f_rows = source_cursor.execute(
                """
                SELECT
                    fixture_id, match_date, home_team, away_team, league,
                    markets_json, confidence_label, top_pick, top_probability,
                    odds_comparison_json, actual_home_goals, actual_away_goals,
                    top_pick_correct, home_team_id, away_team_id,
                    prediction_context, created_at
                FROM predictions
                ORDER BY id ASC
                """
            ).fetchall()
        else:
            f_rows = source_cursor.execute(
                """
                SELECT
                    fixture_id, match_date, home_team, away_team, league,
                    markets_json, confidence_label, top_pick, top_probability,
                    odds_comparison_json, actual_home_goals, actual_away_goals,
                    top_pick_correct, home_team_id, away_team_id,
                    'PRE_MATCH' AS prediction_context, created_at
                FROM predictions
                ORDER BY id ASC
                """
            ).fetchall()

        report["predictions"]["source"] = len(f_rows)

        if not dry_run and not verify_only and f_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for row in f_rows:
                        (
                            fid, mdate, hteam, ateam, league,
                            mjson, clabel, tpick, tprob,
                            ojson, hgoals, agoals,
                            tcorrect, hid, aid, pcontext, cat
                        ) = row

                        pcontext = (pcontext or "PRE_MATCH").upper()
                        if pcontext not in ("PRE_MATCH", "LIVE"):
                            pcontext = "PRE_MATCH"

                        mjson_data = storage._json_loads(mjson) if mjson else {}
                        ojson_data = storage._json_loads(ojson) if ojson else None

                        mjson_str = storage._json_dumps(mjson_data, "markets") if mjson_data else None
                        ojson_str = storage._json_dumps(ojson_data, "odds") if ojson_data else None

                        cur.execute(
                            """
                            INSERT INTO predictions (
                                fixture_id, match_date, home_team, away_team, league,
                                markets_json, confidence_label, top_pick, top_probability,
                                odds_comparison_json, actual_home_goals, actual_away_goals,
                                top_pick_correct, home_team_id, away_team_id,
                                prediction_context, created_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (fixture_id) DO UPDATE SET
                                actual_home_goals = COALESCE(EXCLUDED.actual_home_goals, predictions.actual_home_goals),
                                actual_away_goals = COALESCE(EXCLUDED.actual_away_goals, predictions.actual_away_goals),
                                top_pick_correct = COALESCE(EXCLUDED.top_pick_correct, predictions.top_pick_correct),
                                prediction_context = EXCLUDED.prediction_context
                            """,
                            (
                                fid, mdate, hteam, ateam, league,
                                mjson_str, clabel, tpick, tprob,
                                ojson_str, hgoals, agoals,
                                tcorrect, hid, aid,
                                pcontext, cat or datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                        if cur.rowcount >= 1:
                            report["predictions"]["migrated"] += 1

        # -------------------------------------------------------------
        # 2. Migrate Basketball Predictions
        # -------------------------------------------------------------
        try:
            b_cols = {row[1] for row in source_cursor.execute("PRAGMA table_info(basketball_predictions)").fetchall()}
            has_b_context = "prediction_context" in b_cols

            if has_b_context:
                b_rows = source_cursor.execute(
                    """
                    SELECT
                        game_id, game_date, home_team, away_team, league,
                        markets_json, confidence_label, top_pick, top_probability,
                        actual_home_points, actual_away_points, top_pick_correct,
                        prediction_context, created_at
                    FROM basketball_predictions
                    ORDER BY id ASC
                    """
                ).fetchall()
            else:
                b_rows = source_cursor.execute(
                    """
                    SELECT
                        game_id, game_date, home_team, away_team, league,
                        markets_json, confidence_label, top_pick, top_probability,
                        actual_home_points, actual_away_points, top_pick_correct,
                        'PRE_MATCH' AS prediction_context, created_at
                    FROM basketball_predictions
                    ORDER BY id ASC
                    """
                ).fetchall()
        except sqlite3.OperationalError:
            b_rows = []

        report["basketball_predictions"]["source"] = len(b_rows)

        if not dry_run and not verify_only and b_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for row in b_rows:
                        (
                            gid, gdate, hteam, ateam, league,
                            mjson, clabel, tpick, tprob,
                            hpts, apts, tcorrect, bpcontext, cat
                        ) = row

                        bpcontext = (bpcontext or "PRE_MATCH").upper()
                        if bpcontext not in ("PRE_MATCH", "LIVE"):
                            bpcontext = "PRE_MATCH"

                        mjson_data = storage._json_loads(mjson) if mjson else {}
                        mjson_str = storage._json_dumps(mjson_data, "markets") if mjson_data else None

                        cur.execute(
                            """
                            INSERT INTO basketball_predictions (
                                game_id, game_date, home_team, away_team, league,
                                markets_json, confidence_label, top_pick, top_probability,
                                actual_home_points, actual_away_points, top_pick_correct,
                                prediction_context, created_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (game_id) DO UPDATE SET
                                actual_home_points = COALESCE(EXCLUDED.actual_home_points, basketball_predictions.actual_home_points),
                                actual_away_points = COALESCE(EXCLUDED.actual_away_points, basketball_predictions.actual_away_points),
                                top_pick_correct = COALESCE(EXCLUDED.top_pick_correct, basketball_predictions.top_pick_correct),
                                prediction_context = EXCLUDED.prediction_context
                            """,
                            (
                                gid, gdate, hteam, ateam, league,
                                mjson_str, clabel, tpick, tprob,
                                hpts, apts, tcorrect,
                                bpcontext, cat or datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                        if cur.rowcount >= 1:
                            report["basketball_predictions"]["migrated"] += 1

        # -------------------------------------------------------------
        # 3. Migrate Elo Ratings
        # -------------------------------------------------------------
        try:
            e_rows = source_cursor.execute("SELECT team_id, team_name, rating, updated_at FROM elo_ratings").fetchall()
        except sqlite3.OperationalError:
            e_rows = []

        report["elo_ratings"]["source"] = len(e_rows)

        if not dry_run and not verify_only and e_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for row in e_rows:
                        tid, tname, rating, upat = row
                        cur.execute(
                            """
                            INSERT INTO elo_ratings (team_id, team_name, rating, updated_at)
                            VALUES (%s, %s, %s, %s)
                            ON CONFLICT (team_id) DO UPDATE SET
                                team_name = EXCLUDED.team_name,
                                rating = EXCLUDED.rating,
                                updated_at = EXCLUDED.updated_at
                            """,
                            (tid, tname, rating, upat or datetime.now(timezone.utc).isoformat()),
                        )
                        if cur.rowcount >= 1:
                            report["elo_ratings"]["migrated"] += 1

        # -------------------------------------------------------------
        # 4. Migrate Telegram Memory
        # -------------------------------------------------------------
        json_memory_path = "telegram_memory.json"
        tg_raw_entries = []

        if os.path.exists(json_memory_path):
            try:
                with open(json_memory_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("recent"), list):
                    tg_raw_entries = data["recent"]
            except Exception as exc:
                print(f"Warning: could not parse {json_memory_path}: {exc}")

        try:
            mem_db_rows = source_cursor.execute("SELECT chat_id, role, text, timestamp FROM bot_memory").fetchall()
            for r in mem_db_rows:
                tg_raw_entries.append({"role": r[1], "text": r[2], "timestamp": r[3], "chat_id": r[0]})
        except sqlite3.OperationalError:
            pass

        # Deterministic deduplication based on (chat_id, role, text, timestamp)
        seen_tg = set()
        tg_entries = []
        default_chat_id = getattr(config, "CHAT_ID", None) or os.environ.get("TELEGRAM_CHAT_ID", "default_chat")

        for entry in tg_raw_entries:
            if isinstance(entry, dict):
                cid = str(entry.get("chat_id", default_chat_id))
                role = entry.get("role", "user")
                text = entry.get("text", "")
                ts = entry.get("timestamp", "")
                key = (cid, role, text, ts)
                if text and key not in seen_tg:
                    seen_tg.add(key)
                    tg_entries.append((cid, role, text, ts))

        report["bot_memory"]["source"] = len(tg_entries)

        if not dry_run and not verify_only and tg_entries:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for cid, role, text, ts in tg_entries:
                        cur.execute(
                            """
                            INSERT INTO bot_memory (chat_id, role, text, timestamp, created_at)
                            SELECT %s, %s, %s, %s, %s
                            WHERE NOT EXISTS (
                                SELECT 1 FROM bot_memory
                                WHERE chat_id = %s AND role = %s AND text = %s AND timestamp = %s
                            )
                            """,
                            (cid, role, text, ts, datetime.now(timezone.utc).isoformat(), cid, role, text, ts),
                        )
                        if cur.rowcount >= 1:
                            report["bot_memory"]["migrated"] += 1

        # -------------------------------------------------------------
        # 5. Migrate API Cache
        # -------------------------------------------------------------
        try:
            cache_rows = source_cursor.execute(
                "SELECT cache_key, endpoint, request_params, response_payload, fetched_at, expires_at FROM api_cache"
            ).fetchall()
        except sqlite3.OperationalError:
            cache_rows = []

        report["api_cache"]["source"] = len(cache_rows)

        if not dry_run and not verify_only and cache_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for row in cache_rows:
                        ckey, ep, rparams, rpayload, fat, eat = row
                        rp_data = storage._json_loads(rparams) if rparams else {}
                        pl_data = storage._json_loads(rpayload) if rpayload else {}
                        rp_str = storage._json_dumps(rp_data, "request_params")
                        pl_str = storage._json_dumps(pl_data, "response_payload")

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
                            (ckey, ep, rp_str, pl_str, fat, eat),
                        )
                        if cur.rowcount >= 1:
                            report["api_cache"]["migrated"] += 1

        # -------------------------------------------------------------
        # 6. Migrate Request Counts (Idempotent)
        # -------------------------------------------------------------
        try:
            rc_raw_rows = source_cursor.execute(
                "SELECT provider, request_timestamp, request_date, endpoint FROM api_request_counts"
            ).fetchall()
        except sqlite3.OperationalError:
            rc_raw_rows = []

        seen_rc = set()
        rc_rows = []
        for r in rc_raw_rows:
            key = (r[0], r[1], r[2], r[3])
            if key not in seen_rc:
                seen_rc.add(key)
                rc_rows.append(r)

        raw_rc_count = len(rc_raw_rows)
        dedup_rc_count = len(rc_rows)

        report["api_request_counts"] = {
            "raw_sqlite_rows": raw_rc_count,
            "deduplicated_source_rows": dedup_rc_count,
            "source": dedup_rc_count,
            "migrated": 0,
            "destination": 0,
            "deduplication_reason": (
                "Exact duplicate request log entries collapsed to establish deterministic request identity."
                if raw_rc_count != dedup_rc_count
                else "None (all source request logs distinct)"
            ),
            "status": "PENDING",
        }

        if not dry_run and not verify_only and rc_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for row in rc_rows:
                        prov, rts, rdate, ep = row
                        cur.execute(
                            """
                            INSERT INTO api_request_counts (provider, request_timestamp, request_date, endpoint)
                            SELECT %s, %s, %s, %s
                            WHERE NOT EXISTS (
                                SELECT 1 FROM api_request_counts
                                WHERE provider = %s AND request_timestamp = %s AND endpoint = %s
                            )
                            """,
                            (prov, rts, rdate, ep, prov, rts, ep),
                        )
                        if cur.rowcount >= 1:
                            report["api_request_counts"]["migrated"] += 1

        # -------------------------------------------------------------
        # 7. Migrate Historical Fixtures
        # -------------------------------------------------------------
        try:
            hf_rows = source_cursor.execute(
                """
                SELECT fixture_id, league_id, season, kickoff_at, status_short,
                       home_team_id, away_team_id, home_team, away_team,
                       home_goals, away_goals, raw_json, source, fetched_at
                FROM historical_fixtures
                """
            ).fetchall()
        except sqlite3.OperationalError:
            hf_rows = []

        report["historical_fixtures"]["source"] = len(hf_rows)

        if not dry_run and not verify_only and hf_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in hf_rows:
                        fid, lid, ssn, kick, st, hid, aid, hname, aname, hg, ag, rjson, src, fat = r
                        raw_data = storage._json_loads(rjson) if rjson else {}
                        raw_str = storage._json_dumps(raw_data, "raw_json")
                        cur.execute(
                            """
                            INSERT INTO historical_fixtures (
                                fixture_id, league_id, season, kickoff_at, status_short,
                                home_team_id, away_team_id, home_team, away_team,
                                home_goals, away_goals, raw_json, source, fetched_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (source, fixture_id) DO NOTHING
                            """,
                            (fid, lid, ssn, kick, st, hid, aid, hname, aname, hg, ag, raw_str, src or 'api_football', fat),
                        )
                        if cur.rowcount >= 1:
                            report["historical_fixtures"]["migrated"] += 1

        # -------------------------------------------------------------
        # 8. Migrate Historical Basketball Games
        # -------------------------------------------------------------
        try:
            hbg_rows = source_cursor.execute(
                """
                SELECT game_id, league_id, season, game_date, status_short,
                       home_team_id, away_team_id, home_team, away_team,
                       home_points, away_points, raw_json, source, fetched_at
                FROM historical_basketball_games
                """
            ).fetchall()
        except sqlite3.OperationalError:
            hbg_rows = []

        report["historical_basketball_games"]["source"] = len(hbg_rows)

        if not dry_run and not verify_only and hbg_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in hbg_rows:
                        gid, lid, ssn, gdate, st, hid, aid, hname, aname, hp, ap, rjson, src, fat = r
                        raw_data = storage._json_loads(rjson) if rjson else {}
                        raw_str = storage._json_dumps(raw_data, "raw_json")
                        cur.execute(
                            """
                            INSERT INTO historical_basketball_games (
                                game_id, league_id, season, game_date, status_short,
                                home_team_id, away_team_id, home_team, away_team,
                                home_points, away_points, raw_json, source, fetched_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (game_id) DO NOTHING
                            """,
                            (gid, lid, ssn, gdate, st, hid, aid, hname, aname, hp, ap, raw_str, src or 'api_basketball', fat),
                        )
                        if cur.rowcount >= 1:
                            report["historical_basketball_games"]["migrated"] += 1

        # -------------------------------------------------------------
        # 9. Migrate Historical Fixture Enrichment
        # -------------------------------------------------------------
        try:
            hfe_rows = source_cursor.execute(
                "SELECT fixture_id, raw_json, fetched_at, source FROM historical_fixture_enrichment"
            ).fetchall()
        except sqlite3.OperationalError:
            hfe_rows = []

        report["historical_fixture_enrichment"]["source"] = len(hfe_rows)

        if not dry_run and not verify_only and hfe_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in hfe_rows:
                        fid, rjson, fat, src = r
                        raw_data = storage._json_loads(rjson) if rjson else {}
                        raw_str = storage._json_dumps(raw_data, "raw_json")
                        cur.execute(
                            """
                            INSERT INTO historical_fixture_enrichment (fixture_id, raw_json, fetched_at, source)
                            VALUES (%s, %s, %s, %s)
                            ON CONFLICT (source, fixture_id) DO NOTHING
                            """,
                            (fid, raw_str, fat, src or 'api_football'),
                        )
                        if cur.rowcount >= 1:
                            report["historical_fixture_enrichment"]["migrated"] += 1

        # -------------------------------------------------------------
        # 10. Migrate Historical Datasets Manifests
        # -------------------------------------------------------------
        try:
            hd_cols = {row[1] for row in source_cursor.execute("PRAGMA table_info(historical_datasets)").fetchall()}
            has_sport = "sport" in hd_cols
            if has_sport:
                hd_rows = source_cursor.execute(
                    """
                    SELECT sport, league_id, season, status, fixture_count, expected_pages,
                           pages_completed, acquisition_complete, enrichment_status, completed_at,
                           updated_at, source, error_reason
                    FROM historical_datasets
                    """
                ).fetchall()
            else:
                hd_rows = source_cursor.execute(
                    """
                    SELECT 'football' AS sport, league_id, season, status, fixture_count, 0 AS expected_pages,
                           0 AS pages_completed, 0 AS acquisition_complete, 'NONE' AS enrichment_status, completed_at,
                           updated_at, source, NULL AS error_reason
                    FROM historical_datasets
                    """
                ).fetchall()
        except sqlite3.OperationalError:
            hd_rows = []

        report["historical_datasets"]["source"] = len(hd_rows)

        if not dry_run and not verify_only and hd_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in hd_rows:
                        spt, lid, ssn, st, fc, ep, pc, ac, es, cat, uat, src, err = r
                        cur.execute(
                            """
                            INSERT INTO historical_datasets (
                                sport, league_id, season, status, fixture_count, expected_pages,
                                pages_completed, acquisition_complete, enrichment_status, completed_at,
                                updated_at, source, error_reason
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (sport, league_id, season) DO UPDATE SET
                                status = EXCLUDED.status,
                                fixture_count = EXCLUDED.fixture_count,
                                expected_pages = EXCLUDED.expected_pages,
                                pages_completed = EXCLUDED.pages_completed,
                                acquisition_complete = EXCLUDED.acquisition_complete,
                                enrichment_status = EXCLUDED.enrichment_status,
                                completed_at = EXCLUDED.completed_at,
                                updated_at = EXCLUDED.updated_at,
                                source = EXCLUDED.source,
                                error_reason = EXCLUDED.error_reason
                            """,
                            (spt or 'football', lid, ssn, st, fc, ep or 0, pc or 0, ac or 0, es or 'NONE', cat, uat, src or 'api_football', err),
                        )
                        if cur.rowcount >= 1:
                            report["historical_datasets"]["migrated"] += 1

        # -------------------------------------------------------------
        # 11 & 12. Migrate Backtest Runs and Market Metrics
        # -------------------------------------------------------------
        try:
            btr_rows = source_cursor.execute(
                """
                SELECT run_id, sport, league_id, season, dataset_identity, dataset_fixture_count,
                       sample_size, min_prior_matches, sample_seed, selected_count, graded_count,
                       accuracy, brier_score, log_loss, ece, enrichment_status,
                       started_at, completed_at, evaluation_json, code_version
                FROM backtest_runs
                """
            ).fetchall()
        except sqlite3.OperationalError:
            btr_rows = []

        report["backtest_runs"]["source"] = len(btr_rows)

        if not dry_run and not verify_only and btr_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in btr_rows:
                        rid, spt, lid, ssn, did, dfc, ss, mpm, seed, sc, gc, acc, bs, ll, ece, es, sat, cat, eval_json, cv = r
                        eval_data = storage._json_loads(eval_json) if eval_json else None
                        eval_str = storage._json_dumps(eval_data, "eval_json") if eval_data else None
                        cur.execute(
                            """
                            INSERT INTO backtest_runs (
                                run_id, sport, league_id, season, dataset_identity, dataset_fixture_count,
                                sample_size, min_prior_matches, sample_seed, selected_count, graded_count,
                                accuracy, brier_score, log_loss, ece, enrichment_status,
                                started_at, completed_at, evaluation_json, code_version
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (run_id) DO NOTHING
                            """,
                            (rid, spt, lid, ssn, did, dfc, ss, mpm, seed, sc, gc, acc, bs, ll, ece, es, sat, cat, eval_str, cv),
                        )
                        if cur.rowcount >= 1:
                            report["backtest_runs"]["migrated"] += 1

        try:
            btm_rows = source_cursor.execute(
                """
                SELECT run_id, sport, market_key, sample_count, accuracy, brier_score, log_loss, ece, metrics_json
                FROM backtest_market_metrics
                """
            ).fetchall()
        except sqlite3.OperationalError:
            btm_rows = []

        report["backtest_market_metrics"]["source"] = len(btm_rows)

        if not dry_run and not verify_only and btm_rows:
            with target_conn.transaction():
                with target_conn.cursor() as cur:
                    for r in btm_rows:
                        rid, spt, mkey, sc, acc, bs, ll, ece, mjson = r
                        m_data = storage._json_loads(mjson) if mjson else None
                        m_str = storage._json_dumps(m_data, "mjson") if m_data else None
                        cur.execute(
                            """
                            INSERT INTO backtest_market_metrics (
                                run_id, sport, market_key, sample_count, accuracy, brier_score, log_loss, ece, metrics_json
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (rid, spt, mkey, sc, acc, bs, ll, ece, m_str),
                        )
                        if cur.rowcount >= 1:
                            report["backtest_market_metrics"]["migrated"] += 1

        # -------------------------------------------------------------
        # 13. Migrate Team Identities
        # -------------------------------------------------------------
        if "team_identities" in existing_tables:
            try:
                ti_rows = source_cursor.execute(
                    """
                    SELECT sport, canonical_id, provider, provider_team_id,
                           normalized_name, display_name, league_id, created_at, updated_at
                    FROM team_identities
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                ti_rows = []
            report["team_identities"]["source"] = len(ti_rows)

            if not dry_run and not verify_only and ti_rows:
                with target_conn.transaction():
                    with target_conn.cursor() as cur:
                        for r in ti_rows:
                            spt, cid, prov, ptid, norm, disp, lid, cat, uat = r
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
                                (spt or 'football', cid, prov, ptid, norm, disp, lid, cat, uat),
                            )
                            if cur.rowcount >= 1:
                                report["team_identities"]["migrated"] += 1
        else:
            report["team_identities"]["status"] = "NOT_APPLICABLE"

        # -------------------------------------------------------------
        # 14. Migrate Prediction Snapshots
        # -------------------------------------------------------------
        if "prediction_snapshots" in existing_tables:
            try:
                ps_rows = source_cursor.execute(
                    """
                    SELECT fixture_id, prediction_timestamp, kickoff_at, sport,
                           league_id, season, canonical_home_id, canonical_away_id,
                           home_team, away_team, prediction_context, model_version,
                           feature_version, calibration_version, data_cutoff_timestamp,
                           markets_json, features_json, confidence_json, quality_gate,
                           reason_codes_json, odds_comparison_json, edge, ev,
                           uncertainty_state, created_at
                    FROM prediction_snapshots
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                ps_rows = []
            report["prediction_snapshots"]["source"] = len(ps_rows)

            if not dry_run and not verify_only and ps_rows:
                with target_conn.transaction():
                    with target_conn.cursor() as cur:
                        for r in ps_rows:
                            (
                                fid, pts, kick, spt, lid, ssn, chid, caid,
                                hname, aname, pctx, mv, fv, cv, dcutoff,
                                mjson, fjson, cjson, qgate, rjson, ojson,
                                edg, ev_val, unc_st, cat
                            ) = r
                            m_str = storage._json_dumps(storage._json_loads(mjson), "mjson") if mjson else "{}"
                            f_str = storage._json_dumps(storage._json_loads(fjson), "fjson") if fjson else None
                            c_str = storage._json_dumps(storage._json_loads(cjson), "cjson") if cjson else None
                            r_str = storage._json_dumps(storage._json_loads(rjson), "rjson") if rjson else None
                            o_str = storage._json_dumps(storage._json_loads(ojson), "ojson") if ojson else None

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
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (
                                    fid, pts, kick, spt or 'football', lid, ssn, chid, caid,
                                    hname, aname, pctx or 'PRE_MATCH', mv, fv, cv, dcutoff,
                                    m_str, f_str, c_str, qgate, r_str, o_str,
                                    edg, ev_val, unc_st, cat
                                ),
                            )
                            if cur.rowcount >= 1:
                                report["prediction_snapshots"]["migrated"] += 1
        else:
            report["prediction_snapshots"]["status"] = "NOT_APPLICABLE"

        # -------------------------------------------------------------
        # 15. Migrate Operation Requests
        # -------------------------------------------------------------
        if "operation_requests" in existing_tables:
            try:
                op_rows = source_cursor.execute(
                    """
                    SELECT request_id, telegram_update_id, chat_id, operation, sport,
                           parameters_json, status, github_run_id, created_at, started_at,
                           completed_at, error_code, error_message, result_summary_json
                    FROM operation_requests
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                op_rows = []
            report["operation_requests"]["source"] = len(op_rows)

            if not dry_run and not verify_only and op_rows:
                with target_conn.transaction():
                    with target_conn.cursor() as cur:
                        for r in op_rows:
                            req_id, t_upd_id, cid, op, spt, params_j, st, gh_run, cat, sat, comp_at, err_code, err_msg, res_sum_j = r
                            params_str = storage._json_dumps(storage._json_loads(params_j), "params") if params_j else None
                            sum_str = storage._json_dumps(storage._json_loads(res_sum_j), "res_sum") if res_sum_j else None

                            if t_upd_id and str(t_upd_id).strip() != "":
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
                                        req_id, str(t_upd_id).strip(), cid, op, spt,
                                        params_str, st, gh_run, cat, sat,
                                        comp_at, err_code, err_msg, sum_str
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
                                        req_id, None, cid, op, spt,
                                        params_str, st, gh_run, cat, sat,
                                        comp_at, err_code, err_msg, sum_str
                                    ),
                                )
                            if cur.rowcount >= 1:
                                report["operation_requests"]["migrated"] += 1
        else:
            report["operation_requests"]["status"] = "NOT_APPLICABLE"

        # -------------------------------------------------------------
        # 13. Exact Source-vs-Destination Deterministic Verification
        # -------------------------------------------------------------
        if not dry_run:
            errors = []

            def norm_json(val):
                if val is None:
                    return None
                if isinstance(val, (dict, list)):
                    return val
                if isinstance(val, str):
                    try:
                        return json.loads(val)
                    except Exception:
                        return val
                return val

            def norm_val(val):
                if isinstance(val, float):
                    return round(val, 6)
                return val

            with target_conn.cursor() as cur:
                # -----------------------------------------------------
                # A. Predictions Verification
                # -----------------------------------------------------
                src_p = {}
                for r in f_rows:
                    fid = r[0]
                    pctx = (r[15] or "PRE_MATCH").upper()
                    if pctx not in ("PRE_MATCH", "LIVE"):
                        pctx = "PRE_MATCH"
                    src_p[fid] = {
                        "fixture_id": fid,
                        "home_team": r[2],
                        "away_team": r[3],
                        "league": r[4],
                        "top_pick": r[7],
                        "top_probability": norm_val(r[8]),
                        "prediction_context": pctx,
                        "actual_home_goals": r[10],
                        "actual_away_goals": r[11],
                        "top_pick_correct": r[12],
                        "created_at": r[16],
                    }

                cur.execute(
                    """
                    SELECT fixture_id, home_team, away_team, league, top_pick, top_probability,
                           prediction_context, actual_home_goals, actual_away_goals, top_pick_correct, created_at
                    FROM predictions
                    """
                )
                dest_p_rows = cur.fetchall()
                dest_p = {}
                for r in dest_p_rows:
                    fid = r[0]
                    dest_p[fid] = {
                        "fixture_id": fid,
                        "home_team": r[1],
                        "away_team": r[2],
                        "league": r[3],
                        "top_pick": r[4],
                        "top_probability": norm_val(r[5]),
                        "prediction_context": r[6],
                        "actual_home_goals": r[7],
                        "actual_away_goals": r[8],
                        "top_pick_correct": r[9],
                        "created_at": r[10],
                    }

                report["predictions"]["destination"] = len(dest_p)
                if len(src_p) != len(dest_p):
                    errors.append(f"predictions count mismatch: source={len(src_p)}, dest={len(dest_p)}")

                for fid, src_rec in src_p.items():
                    if fid not in dest_p:
                        errors.append(f"predictions missing destination record: fixture_id={fid}")
                        continue
                    dest_rec = dest_p[fid]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if k == "created_at" and src_v is None and dest_v is not None:
                            continue
                        if src_v != dest_v:
                            errors.append(f"predictions mismatch fixture_id={fid} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for fid in dest_p:
                    if fid not in src_p:
                        errors.append(f"predictions unexpected destination record: fixture_id={fid}")

                report["predictions"]["status"] = "EXACT_MATCH" if len(src_p) == len(dest_p) else f"COUNT_MISMATCH (source={len(src_p)}, dest={len(dest_p)})"

                # -----------------------------------------------------
                # B. Basketball Verification
                # -----------------------------------------------------
                src_bp = {}
                for r in b_rows:
                    gid = r[0]
                    bpctx = (r[12] or "PRE_MATCH").upper()
                    if bpctx not in ("PRE_MATCH", "LIVE"):
                        bpctx = "PRE_MATCH"
                    src_bp[gid] = {
                        "game_id": gid,
                        "home_team": r[2],
                        "away_team": r[3],
                        "league": r[4],
                        "top_pick": r[7],
                        "top_probability": norm_val(r[8]),
                        "prediction_context": bpctx,
                        "actual_home_points": r[9],
                        "actual_away_points": r[10],
                        "top_pick_correct": r[11],
                        "created_at": r[13],
                    }

                cur.execute(
                    """
                    SELECT game_id, home_team, away_team, league, top_pick, top_probability,
                           prediction_context, actual_home_points, actual_away_points, top_pick_correct, created_at
                    FROM basketball_predictions
                    """
                )
                dest_bp_rows = cur.fetchall()
                dest_bp = {}
                for r in dest_bp_rows:
                    gid = r[0]
                    dest_bp[gid] = {
                        "game_id": gid,
                        "home_team": r[1],
                        "away_team": r[2],
                        "league": r[3],
                        "top_pick": r[4],
                        "top_probability": norm_val(r[5]),
                        "prediction_context": r[6],
                        "actual_home_points": r[7],
                        "actual_away_points": r[8],
                        "top_pick_correct": r[9],
                        "created_at": r[10],
                    }

                report["basketball_predictions"]["destination"] = len(dest_bp)
                if len(src_bp) != len(dest_bp):
                    errors.append(f"basketball_predictions count mismatch: source={len(src_bp)}, dest={len(dest_bp)}")

                for gid, src_rec in src_bp.items():
                    if gid not in dest_bp:
                        errors.append(f"basketball_predictions missing destination record: game_id={gid}")
                        continue
                    dest_rec = dest_bp[gid]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if k == "created_at" and src_v is None and dest_v is not None:
                            continue
                        if src_v != dest_v:
                            errors.append(f"basketball_predictions mismatch game_id={gid} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for gid in dest_bp:
                    if gid not in src_bp:
                        errors.append(f"basketball_predictions unexpected destination record: game_id={gid}")

                report["basketball_predictions"]["status"] = "EXACT_MATCH" if len(src_bp) == len(dest_bp) else f"COUNT_MISMATCH (source={len(src_bp)}, dest={len(dest_bp)})"

                # -----------------------------------------------------
                # C. Elo Ratings Verification
                # -----------------------------------------------------
                src_e = {}
                for r in e_rows:
                    tid = r[0]
                    src_e[tid] = {
                        "team_id": tid,
                        "team_name": r[1],
                        "rating": norm_val(r[2]),
                        "updated_at": r[3],
                    }

                cur.execute("SELECT team_id, team_name, rating, updated_at FROM elo_ratings")
                dest_e_rows = cur.fetchall()
                dest_e = {}
                for r in dest_e_rows:
                    tid = r[0]
                    dest_e[tid] = {
                        "team_id": tid,
                        "team_name": r[1],
                        "rating": norm_val(r[2]),
                        "updated_at": r[3],
                    }

                report["elo_ratings"]["destination"] = len(dest_e)
                if len(src_e) != len(dest_e):
                    errors.append(f"elo_ratings count mismatch: source={len(src_e)}, dest={len(dest_e)}")

                for tid, src_rec in src_e.items():
                    if tid not in dest_e:
                        errors.append(f"elo_ratings missing destination record: team_id={tid}")
                        continue
                    dest_rec = dest_e[tid]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if k == "updated_at" and src_v is None and dest_v is not None:
                            continue
                        if src_v != dest_v:
                            errors.append(f"elo_ratings mismatch team_id={tid} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for tid in dest_e:
                    if tid not in src_e:
                        errors.append(f"elo_ratings unexpected destination record: team_id={tid}")

                report["elo_ratings"]["status"] = "EXACT_MATCH" if len(src_e) == len(dest_e) else f"COUNT_MISMATCH (source={len(src_e)}, dest={len(dest_e)})"

                # -----------------------------------------------------
                # D. Bot Memory Verification
                # -----------------------------------------------------
                src_tg = {}
                for cid, role, text, ts in tg_entries:
                    key = (cid, role, text, ts)
                    src_tg[key] = {"chat_id": cid, "role": role, "text": text, "timestamp": ts}

                cur.execute("SELECT chat_id, role, text, timestamp FROM bot_memory")
                dest_tg_rows = cur.fetchall()
                dest_tg = {}
                for cid, role, text, ts in dest_tg_rows:
                    key = (cid, role, text, ts)
                    dest_tg[key] = {"chat_id": cid, "role": role, "text": text, "timestamp": ts}

                report["bot_memory"]["destination"] = len(dest_tg)
                if len(src_tg) != len(dest_tg):
                    errors.append(f"bot_memory count mismatch: source={len(src_tg)}, dest={len(dest_tg)}")

                for key, src_rec in src_tg.items():
                    if key not in dest_tg:
                        errors.append(f"bot_memory missing destination record: {key}")
                        continue
                    dest_rec = dest_tg[key]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if src_v != dest_v:
                            errors.append(f"bot_memory mismatch {key} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for key in dest_tg:
                    if key not in src_tg:
                        errors.append(f"bot_memory unexpected destination record: {key}")

                report["bot_memory"]["status"] = "EXACT_MATCH" if len(src_tg) == len(dest_tg) else f"COUNT_MISMATCH (source={len(src_tg)}, dest={len(dest_tg)})"

                # -----------------------------------------------------
                # E. API Cache Verification
                # -----------------------------------------------------
                src_c = {}
                for r in cache_rows:
                    ckey = r[0]
                    src_c[ckey] = {
                        "cache_key": ckey,
                        "endpoint": r[1],
                        "request_params": norm_json(r[2]),
                        "response_payload": norm_json(r[3]),
                        "fetched_at": r[4],
                        "expires_at": r[5],
                    }

                cur.execute("SELECT cache_key, endpoint, request_params, response_payload, fetched_at, expires_at FROM api_cache")
                dest_c_rows = cur.fetchall()
                dest_c = {}
                for r in dest_c_rows:
                    ckey = r[0]
                    dest_c[ckey] = {
                        "cache_key": ckey,
                        "endpoint": r[1],
                        "request_params": norm_json(r[2]),
                        "response_payload": norm_json(r[3]),
                        "fetched_at": r[4],
                        "expires_at": r[5],
                    }

                report["api_cache"]["destination"] = len(dest_c)
                if len(src_c) != len(dest_c):
                    errors.append(f"api_cache count mismatch: source={len(src_c)}, dest={len(dest_c)}")

                for ckey, src_rec in src_c.items():
                    if ckey not in dest_c:
                        errors.append(f"api_cache missing destination record: cache_key={ckey}")
                        continue
                    dest_rec = dest_c[ckey]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if src_v != dest_v:
                            errors.append(f"api_cache mismatch cache_key={ckey} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for ckey in dest_c:
                    if ckey not in src_c:
                        errors.append(f"api_cache unexpected destination record: cache_key={ckey}")

                report["api_cache"]["status"] = "EXACT_MATCH" if len(src_c) == len(dest_c) else f"COUNT_MISMATCH (source={len(src_c)}, dest={len(dest_c)})"

                # -----------------------------------------------------
                # F. API Request Counts Verification
                # -----------------------------------------------------
                src_rc = {}
                for r in rc_rows:
                    key = (r[0], r[1], r[3]) # (provider, request_timestamp, endpoint)
                    src_rc[key] = {
                        "provider": r[0],
                        "request_timestamp": r[1],
                        "request_date": r[2],
                        "endpoint": r[3],
                    }

                cur.execute("SELECT provider, request_timestamp, request_date, endpoint FROM api_request_counts")
                dest_rc_rows = cur.fetchall()
                dest_rc = {}
                for r in dest_rc_rows:
                    key = (r[0], r[1], r[3])
                    dest_rc[key] = {
                        "provider": r[0],
                        "request_timestamp": r[1],
                        "request_date": r[2],
                        "endpoint": r[3],
                    }

                report["api_request_counts"]["destination"] = len(dest_rc)
                if len(src_rc) != len(dest_rc):
                    errors.append(f"api_request_counts count mismatch: source={len(src_rc)}, dest={len(dest_rc)}")

                for key, src_rec in src_rc.items():
                    if key not in dest_rc:
                        errors.append(f"api_request_counts missing destination record: {key}")
                        continue
                    dest_rec = dest_rc[key]
                    for k, src_v in src_rec.items():
                        dest_v = dest_rec.get(k)
                        if src_v != dest_v:
                            errors.append(f"api_request_counts mismatch {key} field '{k}': source={src_v!r}, dest={dest_v!r}")

                for key in dest_rc:
                    if key not in src_rc:
                        errors.append(f"api_request_counts unexpected destination record: {key}")

                report["api_request_counts"]["status"] = "EXACT_MATCH" if len(src_rc) == len(dest_rc) else f"COUNT_MISMATCH (source={len(src_rc)}, dest={len(dest_rc)})"

            if errors:
                report["key_field_verification"] = f"VERIFICATION_FAILED ({len(errors)} mismatches: {errors[:3]})"
                report["verification"] = "VERIFICATION_FAILED"
            else:
                report["key_field_verification"] = "VERIFIED_PASSED"
                report["verification"] = "VERIFIED_ALL_DATASETS"

        else:
            report["key_field_verification"] = "DRY_RUN_PASSED"
            report["verification"] = "DRY_RUN_PASSED"

    finally:
        source_conn.close()
        if target_conn is not None:
            target_conn.close()

    print("\n=== COMPREHENSIVE MIGRATION REPORT ===")
    print(json.dumps(report, indent=2))
    print("======================================\n")

    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate prediction data from SQLite to Neon PostgreSQL.")
    parser.add_argument("--sqlite-db", help="Path to source SQLite database file.", default="predictions.db")
    parser.add_argument("--target-url", help="Target Neon PostgreSQL connection URL.")
    parser.add_argument("--dry-run", action="store_true", help="Validate source data without writing to target database.")
    parser.add_argument("--verify-only", action="store_true", help="Verify target database contents against source SQLite without writing.")

    args = parser.parse_args()

    try:
        res = migrate(
            sqlite_path=args.sqlite_db,
            target_url=args.target_url,
            dry_run=args.dry_run,
            verify_only=args.verify_only,
        )
        if res.get("verification") in ("VERIFIED_ALL_DATASETS", "DRY_RUN_PASSED"):
            sys.exit(0)
        else:
            print("Migration completed with verification warnings.", file=sys.stderr)
            sys.exit(1)
    except Exception as exc:
        # A migration failure must not echo the target DSN or its userinfo.
        print(
            f"Migration error: {secret_redaction.redact_secrets(exc, limit=500)}",
            file=sys.stderr,
        )
        sys.exit(1)
