"""
Production Integration & End-to-End Backtest Test Suite.

Tests:
- Production prediction contract -> storage persistence without default fallbacks
- Real production football pre-match route (main.run_daily) -> storage persistence
- Real production football live route (main.run_daily) -> storage persistence
- Real production basketball route (main.run_daily_basketball) -> storage persistence
- Genuine database-first Football E2E backtest orchestration (no mocked storage getters)
- Genuine database-first Basketball E2E backtest orchestration (no mocked storage getters)
- Actual backtest walk-forward calibration order verification (target fixture T excluded from its own calibrator training)
"""

from tests import completion_helpers
import math
import pytest
from datetime import datetime, timezone

import api_football
import backtest
import basketball_api
import basketball_model
import calibration
import config
import live_model
import main
import market_analysis
import prediction_contract
import prediction_engine
import quality_gate
import storage
import time_utils


# ============================================================================
# 1. PRODUCTION MANUAL ROUTES RUN ON THE KEYLESS LIFECYCLE
# ============================================================================

def test_manual_routes_delegate_to_the_keyless_lifecycle(monkeypatch):
    """Manual prediction and grading must never reach a retired provider.

    Football/basketball Phase 3 model-metadata persistence on the keyless path
    is covered end to end by tests/test_live_pipeline_lifecycle.py (stored model
    inputs for football and live basketball snapshots).
    """
    import basketball_api
    import data_resolver
    import live_lifecycle
    import main

    calls = []
    monkeypatch.setattr(main.storage, "init_db", lambda: None)
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda **kw: calls.append(("discover", kw))
        or {"discovered": 0, "provider_counts": {}},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **kw: calls.append(("prematch", kw))
        or {"processed": 0, "snapshots_saved": 0},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "verify_results",
        lambda **kw: calls.append(("verify_results", kw))
        or {"verified": 0, "stage_failures": []},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "grade",
        lambda **kw: calls.append(("grade", kw))
        or {"graded": 0, "stage_failures": []},
    )

    def _retired(*_args, **_kwargs):
        raise AssertionError("a retired provider must never be called")

    monkeypatch.setattr(data_resolver.api_football, "get_fixtures_by_date", _retired)
    monkeypatch.setattr(data_resolver.api_football, "get_team_statistics", _retired)
    monkeypatch.setattr(basketball_api, "get_games_by_date", _retired)
    monkeypatch.setattr(basketball_api, "get_game_result", _retired)

    main.run_daily("2025-01-10", league_id=39, limit=1, fetch_odds=False)
    main.run_daily_basketball("2025-01-10", 1)
    main.run_grading()
    main.run_grading_basketball()

    assert calls == [
        ("discover", {"sport": "football", "horizon_days": 1, "start_date": "2025-01-09"}),
        (
            "prematch",
            {
                "limit": 1,
                "sport": "football",
                "date_str": "2025-01-10",
                "league_id": 39,
            },
        ),
        ("discover", {"sport": "basketball", "horizon_days": 1, "start_date": "2025-01-09"}),
        (
            "prematch",
            {"limit": 1, "sport": "basketball", "date_str": "2025-01-10"},
        ),
        ("verify_results", {"sport": "football"}),
        ("grade", {"sport": "football"}),
        ("verify_results", {"sport": "basketball"}),
        ("grade", {"sport": "basketball"}),
    ]


# ============================================================================
# 7. REAL DATABASE-FIRST FOOTBALL BACKTEST E2E TEST (NO MOCKED STORAGE GETTERS)
# ============================================================================

def test_football_backtest_database_first_e2e(tmp_path, monkeypatch):
    """Run real Football backtest orchestration database-first using real storage functions and zero API calls."""
    db_file = tmp_path / "e2e_football_backtest.db"
    monkeypatch.setattr(config, "DB_PATH", db_file)
    storage.init_db()

    def fail_api(*args, **kwargs):
        pytest.fail("Live API call attempted during historical backtest!")

    monkeypatch.setattr(api_football, "get_league_fixtures", fail_api)
    monkeypatch.setattr(api_football, "get_league_fixtures_with_metadata", fail_api)

    raw_fixtures = [
        {
            "fixture": {"id": 100 + i, "date": f"2024-01-{i:02d}T15:00:00+00:00", "status": {"short": "FT"}},
            "league": {"id": 39, "season": 2024, "name": "Premier League"},
            "teams": {"home": {"id": 10, "name": "Arsenal"}, "away": {"id": 20, "name": "Chelsea"}},
            "goals": {"home": 2, "away": 1},
        }
        for i in range(1, 25)
    ]

    # Save fixtures through real storage function
    save_res = storage.save_historical_fixtures(raw_fixtures, league_id=39, season=2024, source="football_data_csv")
    assert save_res["valid"] == 24
    assert save_res["inserted"] == 24

    # Mark dataset COMPLETE through real storage function
    completion_helpers.mark_complete(
        league_id=39,
        season=2024,
        fixture_count=24,
        expected_pages=1,
        pages_completed=1,
        acquisition_complete=True,
    )

    # Execute actual backtest entry point against database storage
    result = backtest.run_real_backtest(league_id=39, season=2024, sample_size=5, min_prior_matches=1)

    assert result["status"] == "COMPLETED"
    assert result["graded"] > 0
    assert result["persisted"] is True
    assert len(result["log"]) > 0


# ============================================================================
# 8. REAL DATABASE-FIRST BASKETBALL BACKTEST E2E TEST (NO MOCKED STORAGE GETTERS)
# ============================================================================

def test_basketball_backtest_database_first_e2e(tmp_path, monkeypatch):
    """Run real Basketball backtest orchestration database-first using real storage functions and zero API calls."""
    db_file = tmp_path / "e2e_basketball_backtest.db"
    monkeypatch.setattr(config, "DB_PATH", db_file)
    storage.init_db()

    def fail_api(*args, **kwargs):
        pytest.fail("Live Basketball API call attempted during backtest!")

    monkeypatch.setattr(basketball_api, "get_games_by_date", fail_api)

    raw_games = [
        {
            "id": 200 + i,
            "date": f"2024-01-{i:02d}T20:00:00+00:00",
            "league": {"id": 12, "season": 2024, "name": "NBA"},
            "stage": "Regular Season",
            "teams": {"home": {"id": 1, "name": "Lakers"}, "away": {"id": 2, "name": "Celtics"}},
            "scores": {"home": {"total": 110}, "away": {"total": 105}},
            "status": {"short": "FT"},
        }
        for i in range(1, 25)
    ]

    # Save games through real storage function
    save_res = storage.save_historical_basketball_games(raw_games, league_id=12, season=2024)
    assert save_res["valid"] == 24
    assert save_res["inserted"] == 24

    # Mark dataset COMPLETE through real storage function
    completion_helpers.allow_synthetic_nba_season(monkeypatch, 2024, 24)
    completion_helpers.mark_complete(
        league_id=12,
        season=2024,
        fixture_count=24,
        expected_pages=1,
        pages_completed=1,
        acquisition_complete=True,
        sport="basketball",
    )

    # Execute actual basketball backtest entry point against database storage
    result = backtest.run_basketball_backtest(league_id=12, season=2024, sample_size=5, min_prior_matches=1)

    assert result["status"] == "COMPLETED"
    assert result["graded"] > 0
    assert result["persisted"] is True


# ============================================================================
# 9. ACTUAL BACKTEST CALIBRATION ORDER AND FIXTURE ID EXCLUSION PROOF
# ============================================================================

def test_backtest_actual_calibration_order(tmp_path, monkeypatch):
    """Instrument calibration.train_walk_forward_calibrator to prove target fixture T and its ID are excluded from calibration observations."""
    db_file = tmp_path / "e2e_calib_order.db"
    monkeypatch.setattr(config, "DB_PATH", db_file)
    storage.init_db()

    observed_calibrations = []

    original_train = calibration.train_walk_forward_calibrator

    def instrumented_train(prior_samples, cutoff_timestamp, sport="football"):
        sample_ids = {s.get("fixture_id") for s in prior_samples if s.get("fixture_id") is not None}
        sample_timestamps = [s.get("timestamp") for s in prior_samples]
        observed_calibrations.append((cutoff_timestamp, sample_ids, sample_timestamps))

        for s in prior_samples:
            # Assert strict inequality: every sample in calibration history MUST be strictly earlier than target cutoff_timestamp
            assert time_utils.is_strictly_before(s.get("timestamp"), cutoff_timestamp)

        return original_train(prior_samples, cutoff_timestamp, sport=sport)

    monkeypatch.setattr(calibration, "train_walk_forward_calibrator", instrumented_train)

    raw_fixtures = [
        {
            "fixture": {"id": 300 + i, "date": f"2024-01-{i:02d}T15:00:00+00:00", "status": {"short": "FT"}},
            "league": {"id": 39, "season": 2024, "name": "Premier League"},
            "teams": {"home": {"id": 10, "name": "Team A"}, "away": {"id": 20, "name": "Team B"}},
            "goals": {"home": 1, "away": 0},
        }
        for i in range(1, 25)
    ]

    storage.save_historical_fixtures(raw_fixtures, league_id=39, season=2024, source="football_data_csv")
    completion_helpers.mark_complete(
        league_id=39,
        season=2024,
        fixture_count=24,
        expected_pages=1,
        pages_completed=1,
        acquisition_complete=True,
    )

    res = backtest.run_real_backtest(league_id=39, season=2024, sample_size=5, min_prior_matches=1)

    assert len(observed_calibrations) > 0

    # Prove identity exclusion for each target fixture in backtest log
    for entry in res["log"]:
        target_fid = entry["fixture_id"]
        target_date = entry["date"]
        for cutoff, sample_ids, timestamps in observed_calibrations:
            if cutoff == target_date:
                assert target_fid not in sample_ids, f"Target fixture ID {target_fid} must NOT be present in calibration history at cutoff {cutoff}"
                for ts in timestamps:
                    assert time_utils.is_strictly_before(ts, target_date), f"Sample timestamp {ts} must be strictly before cutoff {target_date}"


def test_basketball_backtest_actual_calibration_order(tmp_path, monkeypatch):
    """Instrument calibration.train_walk_forward_calibrator during basketball backtest to prove target game ID is excluded from calibration history."""
    db_file = tmp_path / "e2e_bball_calib_order.db"
    monkeypatch.setattr(config, "DB_PATH", db_file)
    storage.init_db()

    observed_calibrations = []

    original_train = calibration.train_walk_forward_calibrator

    def instrumented_train(prior_samples, cutoff_timestamp, sport="basketball"):
        sample_ids = {s.get("game_id") or s.get("fixture_id") for s in prior_samples if (s.get("game_id") or s.get("fixture_id")) is not None}
        sample_timestamps = [s.get("timestamp") for s in prior_samples]
        observed_calibrations.append((cutoff_timestamp, sample_ids, sample_timestamps))

        for s in prior_samples:
            assert time_utils.is_strictly_before(s.get("timestamp"), cutoff_timestamp)

        return original_train(prior_samples, cutoff_timestamp, sport=sport)

    monkeypatch.setattr(calibration, "train_walk_forward_calibrator", instrumented_train)

    raw_games = [
        {
            "id": 400 + i,
            "date": f"2024-01-{i:02d}T20:00:00+00:00",
            "league": {"id": 12, "season": 2024, "name": "NBA"},
            "stage": "Regular Season",
            "teams": {"home": {"id": 1, "name": "Lakers"}, "away": {"id": 2, "name": "Celtics"}},
            "scores": {"home": {"total": 110}, "away": {"total": 105}},
            "status": {"short": "FT"},
        }
        for i in range(1, 25)
    ]

    storage.save_historical_basketball_games(raw_games, league_id=12, season=2024)
    completion_helpers.allow_synthetic_nba_season(monkeypatch, 2024, 24)
    completion_helpers.mark_complete(
        league_id=12,
        season=2024,
        fixture_count=24,
        expected_pages=1,
        pages_completed=1,
        acquisition_complete=True,
        sport="basketball",
    )

    res = backtest.run_basketball_backtest(league_id=12, season=2024, sample_size=5, min_prior_matches=1)

    assert len(observed_calibrations) > 0

    for entry in res["log"]:
        target_gid = entry["game_id"]
        target_date = entry["date"]
        for cutoff, sample_ids, timestamps in observed_calibrations:
            if cutoff == target_date:
                assert target_gid not in sample_ids, f"Target game ID {target_gid} must NOT be present in calibration history at cutoff {cutoff}"
                for ts in timestamps:
                    assert time_utils.is_strictly_before(ts, target_date), f"Sample timestamp {ts} must be strictly before cutoff {target_date}"
