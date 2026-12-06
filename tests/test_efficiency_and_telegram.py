"""
Unit and integration tests proving credit efficiency, telegram queries, game details priority,
dynamic data status, historical dataset resumption, health checks, league filtering fail-closed,
next-N horizon behavior, historical queue safety, research diagnostics, and zero real API calls during tests.
"""

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest

import api_football
import basketball_api
import config
import historical_sync
import main
import storage
import telegram_bot


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    """Isolated database and cache directory for every test."""
    db_file = tmp_path / "test_efficiency.db"
    cache_dir = tmp_path / ".api_cache"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(config, "CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(config, "NEON_DATABASE_URL", None)
    monkeypatch.setattr(config, "REQUIRE_NEON", False)
    monkeypatch.setattr(config, "ENVIRONMENT", "development")

    storage.init_db()
    return db_file


# ---------------------------------------------------------------------------
# 1. Missing/malformed league metadata fails filtering in cached & fresh data
# ---------------------------------------------------------------------------

def test_cached_football_league_filtering_fails_closed_on_missing_league(monkeypatch):
    """
    Prove:
    1. Cached full-date responses containing items with missing or malformed league metadata DO NOT pass league filtering when league_id is requested.
    2. Only exact league_id matches are returned.
    """
    sample_fixtures = [
        {"fixture": {"id": 101, "date": "2026-03-30T15:00:00+00:00"}, "league": {"id": 39, "name": "Premier League"}, "teams": {"home": {"name": "Arsenal"}, "away": {"name": "Chelsea"}}},
        {"fixture": {"id": 102, "date": "2026-03-30T17:00:00+00:00"}, "league": {"id": 140, "name": "La Liga"}, "teams": {"home": {"name": "Real Madrid"}, "away": {"name": "Barcelona"}}},
        {"fixture": {"id": 103, "date": "2026-03-30T19:00:00+00:00"}, "teams": {"home": {"name": "Unknown A"}, "away": {"name": "Unknown B"}}},  # Missing league dict!
        {"fixture": {"id": 104, "date": "2026-03-30T21:00:00+00:00"}, "league": {"id": "invalid_id"}, "teams": {"home": {"name": "Unknown C"}, "away": {"name": "Unknown D"}}},  # Malformed league id!
    ]

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.status_code = 200
    mock_resp.headers = {}
    mock_resp.json.return_value = {"response": sample_fixtures}

    monkeypatch.setattr("requests.get", lambda *args, **kwargs: mock_resp)
    monkeypatch.setattr(config, "API_FOOTBALL_KEY", "test_key")

    # Call 1: Populates full-date cache
    all_fixtures = api_football.get_fixtures_by_date("2026-03-30")
    assert len(all_fixtures) == 4

    # Call 2: Hit cached response for specific league 39 -> MUST FAIL CLOSED for missing/malformed/non-matching items!
    pl_fixtures = api_football.get_fixtures_by_date("2026-03-30", league_id=39)
    assert len(pl_fixtures) == 1
    assert pl_fixtures[0]["fixture"]["id"] == 101


# ---------------------------------------------------------------------------
# 2. Basketball date-query credit efficiency and request parameter checking
# ---------------------------------------------------------------------------

def test_basketball_date_query_credit_efficiency_and_params(monkeypatch):
    """
    Prove:
    1. First league-specific query makes exactly 1 API call.
    2. Request parameters contain no 'league' parameter (strictly date + season).
    3. Second query for a different league on the same date makes 0 additional API calls.
    4. Both leagues are correctly filtered from the same cached response.
    """
    sample_games = [
        {"id": 801, "date": "2026-03-30T20:00:00+00:00", "league": {"id": 12, "name": "NBA"}, "teams": {"home": {"name": "Lakers"}, "away": {"name": "Celtics"}}},
        {"id": 802, "date": "2026-03-30T22:00:00+00:00", "league": {"id": 99, "name": "EuroLeague"}, "teams": {"home": {"name": "Real Madrid"}, "away": {"name": "Barca"}}},
    ]

    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.status_code = 200
    mock_resp.headers = {}
    mock_resp.json.return_value = {"response": sample_games}

    captured_params = []

    def mock_requests_get(url, headers, params, timeout):
        captured_params.append(params)
        return mock_resp

    monkeypatch.setattr("requests.get", mock_requests_get)
    monkeypatch.setattr(config, "API_FOOTBALL_KEY", "test_key")

    # First query for league 12
    nba_games = basketball_api.get_games_by_date("2026-03-30", league_id=12)
    assert len(nba_games) == 1
    assert nba_games[0]["id"] == 801
    assert len(captured_params) == 1

    # Check params: MUST NOT contain 'league'
    assert "league" not in captured_params[0]
    assert captured_params[0]["date"] == "2026-03-30"

    # Second query for league 99 on same date -> 0 additional API calls!
    euro_games = basketball_api.get_games_by_date("2026-03-30", league_id=99)
    assert len(euro_games) == 1
    assert euro_games[0]["id"] == 802
    assert len(captured_params) == 1  # 0 additional API calls!


# ---------------------------------------------------------------------------
# 3. Next N multi-date queries & horizon behavior
# ---------------------------------------------------------------------------

def test_next_n_spans_multiple_dates_and_horizon_reporting(monkeypatch):
    """'next N' aggregates persisted lifecycle rows across dates and reports the horizon."""
    import live_lifecycle

    today = datetime.datetime.now(datetime.timezone.utc)
    d1 = (today + datetime.timedelta(days=1)).isoformat()
    d2 = (today + datetime.timedelta(days=2)).isoformat()

    rows = [
        {
            "lifecycle_id": "football:api_football:1",
            "sport": "football",
            "provider": "api_football",
            "provider_fixture_id": "1",
            "league_id": 39,
            "season": 2026,
            "home_team_id": "arsenal",
            "away_team_id": "chelsea",
            "kickoff_at": d1,
            "stage": "TRACKED",
            "provider_status": "NS",
        },
        {
            "lifecycle_id": "football:api_football:2",
            "sport": "football",
            "provider": "api_football",
            "provider_fixture_id": "2",
            "league_id": 39,
            "season": 2026,
            "home_team_id": "liverpool",
            "away_team_id": "everton",
            "kickoff_at": d2,
            "stage": "TRACKED",
            "provider_status": "NS",
        },
    ]
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: rows)
    monkeypatch.setattr(telegram_bot, "_lifecycle_snapshot", lambda row: None)

    # Ask for 20 fixtures when only 2 are tracked in the 14-day horizon
    params = telegram_bot.parse_operation_parameters("fixtures", "Give me the next 20 Premier League fixtures")
    res = telegram_bot.handle_fixtures_op(params)

    assert "Next 20 Football Fixtures" in res
    assert "Arsenal vs Chelsea" in res
    assert "Liverpool vs Everton" in res
    assert "14-day safety horizon" in res

def test_game_details_historical_requires_both_teams(monkeypatch):
    """Prove historical fallback details lookup requires BOTH teams when two teams are specified."""
    hist_spurs = {
        "fixture": {"id": 10, "date": "2025-01-01T15:00:00+00:00", "venue": {"name": "White Hart Lane"}, "status": {"long": "Match Finished"}},
        "league": {"id": 39, "name": "Premier League", "season": 2024},
        "teams": {"home": {"id": 1, "name": "Arsenal"}, "away": {"id": 3, "name": "Tottenham"}},
        "goals": {"home": 2, "away": 0},
    }
    hist_chelsea = {
        "fixture": {"id": 11, "date": "2025-02-01T15:00:00+00:00", "venue": {"name": "Stamford Bridge"}, "status": {"long": "Match Finished"}},
        "league": {"id": 39, "name": "Premier League", "season": 2024},
        "teams": {"home": {"id": 1, "name": "Arsenal"}, "away": {"id": 2, "name": "Chelsea"}},
        "goals": {"home": 1, "away": 1},
    }
    storage.save_historical_fixtures([hist_spurs, hist_chelsea], league_id=39, season=2024)

    monkeypatch.setattr(api_football, "get_fixtures_by_date", lambda date_str, league_id=None: [])

    # Query for Arsenal vs Chelsea MUST NOT return Arsenal vs Tottenham!
    params = telegram_bot.parse_operation_parameters("details", "Give me detailed data for Arsenal vs Chelsea")
    res = telegram_bot.handle_details_op(params)

    assert "Stamford Bridge" in res
    assert "1 - 1" in res
    assert "White Hart Lane" not in res  # Does NOT return arbitrary single-team record!


# ---------------------------------------------------------------------------
# 5. Historical Queue Safety: Default Single Season vs Explicit Seasons
# ---------------------------------------------------------------------------

def test_historical_queue_default_is_target_seasons(monkeypatch):
    """Prove run_historical_queue() defaults to config.TARGET_SEASONS when no seasons/season passed."""
    processed_seasons = []

    def mock_sync_fb(league_id, season, **kwargs):
        processed_seasons.append(season)
        return {"league_id": league_id, "season": season, "status": "COMPLETE", "api_requests_consumed": 0, "quota_budget_stopped": False}

    def mock_sync_bb(league_id, season, **kwargs):
        processed_seasons.append(season)
        return {"sport": "basketball", "league_id": league_id, "season": season, "status": "COMPLETE", "api_requests_consumed": 0, "quota_budget_stopped": False}

    monkeypatch.setattr(historical_sync, "sync_historical_fixtures", mock_sync_fb)
    monkeypatch.setattr(historical_sync, "sync_historical_basketball_games", mock_sync_bb)

    summary = historical_sync.run_historical_queue()

    assert summary["target_seasons"] == config.TARGET_SEASONS
    assert set(processed_seasons) == set(config.TARGET_SEASONS)


def test_historical_queue_explicit_single_and_multi_seasons(monkeypatch):
    """Prove explicit season=2023 and explicit seasons=[2020, 2021] process exact requested seasons."""
    processed_seasons = []

    def mock_sync_fb(league_id, season, **kwargs):
        processed_seasons.append(season)
        return {"league_id": league_id, "season": season, "status": "COMPLETE", "api_requests_consumed": 0, "quota_budget_stopped": False}

    def mock_sync_bb(league_id, season, **kwargs):
        processed_seasons.append(season)
        return {"sport": "basketball", "league_id": league_id, "season": season, "status": "COMPLETE", "api_requests_consumed": 0, "quota_budget_stopped": False}

    monkeypatch.setattr(historical_sync, "sync_historical_fixtures", mock_sync_fb)
    monkeypatch.setattr(historical_sync, "sync_historical_basketball_games", mock_sync_bb)

    s1 = historical_sync.run_historical_queue(season=2023)
    assert s1["target_seasons"] == [2023]

    processed_seasons.clear()

    s2 = historical_sync.run_historical_queue(seasons=[2020, 2021])
    assert s2["target_seasons"] == [2020, 2021]
    assert set(processed_seasons) == {2020, 2021}


# ---------------------------------------------------------------------------
# 6. Structured Failure Stage Diagnostics & Zero Predictions Reporting
# ---------------------------------------------------------------------------

def test_prediction_failure_stage_classification(monkeypatch):
    """
    Prove the manual research helper still classifies every failure stage, and
    that provider error text containing credentials is redacted when rendered.
    """
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    mock_fixture_1 = {"fixture": {"id": 1001, "date": f"{today_str}T15:00:00+00:00", "status": {"short": "NS"}}, "league": {"id": 39, "season": 2024}, "teams": {"home": {"id": 1, "name": "Team A"}, "away": {"id": 2, "name": "Team B"}}}
    mock_fixture_2 = {"fixture": {"id": 1002, "date": f"{today_str}T17:00:00+00:00", "status": {"short": "NS"}}, "league": {"id": 39, "season": 2024}, "teams": {"home": {"id": 3, "name": "Team C"}, "away": {"id": 4, "name": "Team D"}}}
    mock_fixture_3 = {"fixture": {"id": 1003, "date": f"{today_str}T19:00:00+00:00", "status": {"short": "NS"}}, "league": {"id": 39, "season": 2024}, "teams": {"home": {"id": 5, "name": "Team E"}, "away": {"id": 6, "name": "Team F"}}}

    monkeypatch.setattr(telegram_bot, "get_tracked_fixtures_for_date", lambda date_str, league_id=None: [mock_fixture_1, mock_fixture_2, mock_fixture_3])
    monkeypatch.setattr(telegram_bot.agent, "get_league_avg_goals", lambda lid, ssn: 2.5)

    def mock_predict(fixture, avg, fetch_odds=False):
        fid = fixture["fixture"]["id"]
        if fid == 1001:
            return {"insufficient_data": True, "failure_stage": "season_team_stats", "reason": "Season team statistics incomplete."}
        elif fid == 1002:
            return {"insufficient_data": True, "failure_stage": "recent_form", "reason": "Recent form incomplete."}
        else:
            raise RuntimeError("Generic network exception with key=secret_12345")

    monkeypatch.setattr(telegram_bot.agent, "predict_fixture", mock_predict)

    results = telegram_bot.research_football(today_str, quantity=5)
    diag = telegram_bot.research_football.last_diagnostics

    assert results == []
    assert diag["fixtures_found"] == 3
    assert diag["prediction_attempts"] == 3
    assert diag["failure_counts_by_stage"]["season_team_stats"] == 1
    assert diag["failure_counts_by_stage"]["recent_form"] == 1
    assert diag["failure_counts_by_stage"]["exception"] == 1

    # Provider error text is retained for diagnosis but redacted when rendered.
    raw = str(diag["per_fixture_reasons"])
    assert "secret_12345" in raw
    assert "secret_12345" not in telegram_bot._redact(raw)
    assert "REDACTED" in telegram_bot._redact(raw)

def test_basketball_season_for_date():
    """Verify API-Basketball 4-digit season year calculation."""
    d_aug = datetime.date(2024, 8, 15)
    d_jan = datetime.date(2025, 1, 15)

    assert basketball_api._season_for_date(d_aug) == 2024
    assert basketball_api._season_for_date(d_jan) == 2024


# ---------------------------------------------------------------------------
# 8. Zero Real API Calls Enforced
# ---------------------------------------------------------------------------

def test_zero_real_api_calls_enforced(monkeypatch):
    """Ensure tests execute without making real network HTTP calls."""
    def fail_network_call(*args, **kwargs):
        pytest.fail("Real API call attempted during test execution!")

    monkeypatch.setattr("requests.get", fail_network_call)
    monkeypatch.setattr("requests.post", fail_network_call)

    params = telegram_bot.parse_operation_parameters("data_status", "/data_status")
    res = telegram_bot.handle_data_status_op(params)
    assert "HISTORICAL DATASET STATUS" in res


def test_workflow_schedule_safety_no_autonomous_predictions():
    """
    Autonomous scheduling is authorised only for the Phase 2 lifecycle workflow.

    Manual workflows must stay manual, the retired historical acquisition
    workflow must no longer invoke acquisition, and the autonomous workflow must
    define schedules, manual recovery dispatch and concurrency protection.
    """
    import os

    workflows_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".github", "workflows")
    if not os.path.exists(workflows_dir):
        pytest.skip(".github/workflows directory not found")

    manual_workflows = ["daily.yml", "historical.yml", "backtest.yml", "telegram_webhook.yml", "test.yml"]
    for filename in manual_workflows:
        filepath = os.path.join(workflows_dir, filename)
        if not os.path.exists(filepath):
            continue
        with open(filepath, "r", encoding="utf-8") as handle:
            content = handle.read()
        assert "schedule:" not in content, f"Manual workflow '{filename}' must not define a schedule trigger."
        assert "cron:" not in content, f"Manual workflow '{filename}' must not define a cron trigger."

    autonomous_path = os.path.join(workflows_dir, "autonomous.yml")
    assert os.path.exists(autonomous_path), "The autonomous lifecycle workflow is missing."
    with open(autonomous_path, "r", encoding="utf-8") as handle:
        autonomous = handle.read()
    assert "schedule:" in autonomous and "cron:" in autonomous
    assert "workflow_dispatch:" in autonomous, "Autonomous workflow must keep manual recovery dispatch."
    assert "concurrency:" in autonomous, "Autonomous workflow must define concurrency protection."
    assert "--autonomous" in autonomous

    historical_path = os.path.join(workflows_dir, "historical.yml")
    if os.path.exists(historical_path):
        with open(historical_path, "r", encoding="utf-8") as handle:
            historical = handle.read()
        # Historical acquisition is restored but must stay manual-only: it may
        # never define an autonomous schedule (checked above) and must remain
        # explicitly dispatchable.
        assert "workflow_dispatch:" in historical
        assert "--historical-sync" in historical or "--historical-queue" in historical


def test_telegram_control_center_extended_operations():
    """Prove Telegram Control Center supports /status, /provider_status, /api_usage, /coverage, /predictions, /accuracy, /test."""
    res_status = telegram_bot.process_telegram_update("/status")
    assert "PREDICTION CONTROL CENTER HEALTH" in res_status
    assert "MODEL & FEATURE STATUS" in res_status

    res_provider = telegram_bot.process_telegram_update("/provider_status")
    assert "DATA PROVIDER TELEMETRY" in res_provider
    assert "API-Football" in res_provider
    assert "football-data.org" in res_provider

    res_api = telegram_bot.process_telegram_update("/api_usage")
    assert "DATA PROVIDER TELEMETRY" in res_api

    res_cov = telegram_bot.process_telegram_update("/coverage")
    assert "SUPPORTED COMPETITION COVERAGE" in res_cov
    assert "Eredivisie (88)" in res_cov
    assert "Primeira Liga (94)" in res_cov

    res_preds = telegram_bot.process_telegram_update("/predictions")
    assert "RECENT PREDICTION RECORDS" in res_preds

    # Accuracy is measured on settled predictions read from the grading ledger,
    # never from canned text: with no ledger rows it must say so honestly.
    res_acc = telegram_bot.process_telegram_update("/accuracy")
    assert "SETTLED PERFORMANCE" in res_acc
    assert ("No settled" in res_acc) or ("Graded:" in res_acc) or ("unavailable" in res_acc)

    # /test reports observable facts; the suite's own result belongs to CI.
    res_test = telegram_bot.process_telegram_update("/test")
    assert "SYSTEM VERIFICATION SNAPSHOT" in res_test
    assert "Test-suite results are reported by CI" in res_test


def test_prediction_provenance_attachment(monkeypatch):
    """Prove predict_fixture attaches explicit resolver provenance metadata.

    The resolver route is retired, so this model-path test runs it behind the
    documented legacy opt-in instead of treating it as an operational channel.
    """
    monkeypatch.setenv("ENABLE_RETIRED_PROVIDER_RESOLVER", "1")
    fixture = {
        "fixture": {"id": 8801, "date": "2026-04-01T15:00:00+00:00", "status": {"short": "NS"}},
        "teams": {"home": {"id": 10, "name": "Arsenal"}, "away": {"id": 20, "name": "Chelsea"}},
        "league": {"id": 39, "season": 2025, "name": "Premier League"},
    }

    mock_stats = {
        "fixtures": {"played": {"total": 10}},
        "goals": {"for": {"average": {"total": "1.8"}}, "against": {"average": {"total": "0.9"}}},
    }

    with patch.object(api_football, "get_team_statistics", return_value=mock_stats), \
         patch.object(api_football, "get_recent_form", return_value=[{"teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 2, "away": 0}}]), \
         patch.object(api_football, "get_head_to_head", return_value=[]):

        provider_meta = {
            "data_source": "api_football",
            "fallback_used": False,
            "fallback_reason": None,
            "data_scope": "league_39_season_2025",
        }

        result = main.predict_fixture(fixture, 1.35, provider_meta=provider_meta)
        prov = result.get("provenance") or result.get("prediction_record", {}).get("provenance")

        assert prov is not None
        assert prov["provider"] == "api_football"
        assert prov["fallback_used"] is False
        assert prov["data_scope"] == "league_39_season_2025"


def test_provider_id_isolation_secondary_fixture_fails_closed():
    """
    Prove Provider ID Namespace Isolation:
    A secondary provider (football_data_org) fixture passed to predict_fixture
    FAILS CLOSED with INSUFFICIENT_DATA / season_team_stats and DOES NOT attempt
    to call api_football endpoints with football-data.org team IDs.
    """
    fd_fixture = {
        "fixture": {"id": 9991, "date": "2026-04-01T15:00:00+00:00", "status": {"short": "NS"}},
        "teams": {"home": {"id": 57, "name": "Arsenal"}, "away": {"id": 61, "name": "Chelsea"}},
        "league": {"id": 39, "season": 2025, "name": "Premier League"},
        "provider_provenance": {
            "provider": "football_data_org",
            "provider_type": "secondary",
            "provider_team_ids": {"home": 57, "away": 61},
        },
    }

    with patch("api_football.get_team_statistics") as mock_get_stats:
        result = main.predict_fixture(fd_fixture, 1.35)
        assert result["insufficient_data"] is True
        assert result["failure_stage"] == "season_team_stats"
        assert mock_get_stats.call_count == 0  # Zero calls to API-Football endpoints with FD IDs!


def test_conditional_secondary_fallback_zero_calls_on_primary_success():
    """
    Prove Strict Conditional Fallback:
    When primary provider (api_football) returns valid data, secondary provider (football_data_api)
    is called ZERO times.
    """
    from data_resolver import DataResolver

    mock_primary_fixtures = [
        {
            "fixture": {"id": 100, "date": "2026-04-01T15:00:00+00:00", "status": {"short": "NS"}},
            "teams": {"home": {"id": 10, "name": "Arsenal"}, "away": {"id": 20, "name": "Chelsea"}},
            "league": {"id": 39, "season": 2025, "name": "Premier League"},
        }
    ]

    with patch("api_football.get_fixtures_by_date", return_value=mock_primary_fixtures), \
         patch("football_data_api.get_competition_matches") as mock_fd_matches:

        resolver = DataResolver()
        data, meta = resolver.get_fixtures_for_date("2026-04-01", league_id=39)

        assert len(data) == 1
        assert meta["resolver_status"] == "PRIMARY_SUCCESS"
        assert meta["fallback_used"] is False
        assert mock_fd_matches.call_count == 0  # ZERO secondary calls!


def test_unknown_telegram_operation_does_not_trigger_predictions():
    """
    Prove Router Safety:
    An unknown or unclassified natural-language query returns greeting/help clarification
    and NEVER defaults to calling handle_predict_op() or generating predictions.
    """
    with patch("telegram_bot.handle_predict_op") as mock_predict_op:
        res = telegram_bot.process_telegram_update("foobar random text 12345")
        assert "PREDICTION AGENT CONTROL CENTER" in res or "I control and monitor" in res
        assert mock_predict_op.call_count == 0  # ZERO prediction calls!


def test_telegram_fixture_list_reads_lifecycle_records(monkeypatch):
    """
    Prove the Telegram listing reads persisted lifecycle records and never
    performs or relabels a provider query as "tracked".
    """
    import api_football
    import live_lifecycle

    row = {
        "lifecycle_id": "football:api_football:123",
        "sport": "football",
        "provider": "api_football",
        "provider_fixture_id": "123",
        "league_id": 39,
        "season": 2026,
        "home_team_id": "arsenal",
        "away_team_id": "chelsea",
        "kickoff_at": "2026-04-01T15:00:00+00:00",
        "stage": "TRACKED",
        "provider_status": "NS",
    }
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: [row])
    monkeypatch.setattr(telegram_bot, "_lifecycle_snapshot", lambda row: None)
    provider = MagicMock()
    monkeypatch.setattr(api_football, "get_fixtures_by_date", provider)

    fixtures = telegram_bot.get_tracked_fixtures_for_date("2026-04-01")
    assert [fixture["fixture"]["id"] for fixture in fixtures] == [123]
    assert fixtures[0]["lifecycle"]["stage"] == "TRACKED"
    assert fixtures[0]["teams"]["home"]["name"] == "Arsenal"
    assert provider.call_count == 0

def test_h2h_temporal_safety_rejects_future_matches():
    """
    Prove H2H Temporal Safety:
    Matches occurring on or after cutoff_timestamp are REJECTED from H2H history calculations.
    """
    import historical_h2h

    cutoff = "2025-01-10T15:00:00+00:00"

    f_past = {
        "fixture": {"id": 1, "date": "2024-12-01T15:00:00+00:00", "status": {"short": "FT"}},
        "teams": {"home": {"id": 10}, "away": {"id": 20}},
        "goals": {"home": 2, "away": 1},
    }
    f_future = {
        "fixture": {"id": 2, "date": "2025-01-10T16:00:00+00:00", "status": {"short": "FT"}}, # 1 hour after cutoff!
        "teams": {"home": {"id": 10}, "away": {"id": 20}},
        "goals": {"home": 0, "away": 3},
    }

    matches = historical_h2h.historical_h2h_matches([f_past, f_future], home_team_id=10, away_team_id=20, cutoff=cutoff)
    assert len(matches) == 1
    assert matches[0]["fixture"]["id"] == 1  # Only past match included!


def test_main_h2h_temporal_filtering_rules():
    """
    Prove main._h2h_feature temporal safety rules:
    1. H2H before fixture date is allowed.
    2. H2H after fixture date is excluded.
    3. H2H on fixture date is excluded.
    4. Missing/invalid H2H date is excluded.
    5. Backtests/historical predictions cannot use future H2H data.
    6. General H2H provenance remains explicitly GENERAL H2H.
    """
    fixture_date = "2025-01-10T15:00:00+00:00"

    h2h_matches = [
        # 1. Past match -> ALLOWED
        {"fixture": {"id": 1, "date": "2024-12-01T15:00:00+00:00", "status": {"short": "FT"}}, "teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 2, "away": 1}},
        # 2. Match after fixture date -> EXCLUDED
        {"fixture": {"id": 2, "date": "2025-01-11T15:00:00+00:00", "status": {"short": "FT"}}, "teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 3, "away": 0}},
        # 3. Match on exact fixture date/time -> EXCLUDED
        {"fixture": {"id": 3, "date": "2025-01-10T15:00:00+00:00", "status": {"short": "FT"}}, "teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 1, "away": 1}},
        # 4. Match with missing date -> EXCLUDED
        {"fixture": {"id": 4, "status": {"short": "FT"}}, "teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 1, "away": 0}},
        # 5. Match with invalid date -> EXCLUDED
        {"fixture": {"id": 5, "date": "invalid_date_string", "status": {"short": "FT"}}, "teams": {"home": {"id": 10}, "away": {"id": 20}}, "goals": {"home": 2, "away": 2}},
    ]

    import team_identity
    team_identity.bootstrap_historical_team_identity("Team 10", "api_football", 10)
    team_identity.bootstrap_historical_team_identity("Team 20", "api_football", 20)

    with patch("api_football.get_head_to_head", return_value=h2h_matches):
        feature = main._h2h_feature(10, 20, last=6, fixture_date=fixture_date)

        assert feature is not None
        assert feature["meetings"] == 1  # Only fixture #1 included!
        assert feature["goals_for"] == 2.0
        assert feature["goals_against"] == 1.0
        # 6. Provenance explicitly says GENERAL H2H
        assert feature["h2h_scope"] == "GENERAL H2H"
