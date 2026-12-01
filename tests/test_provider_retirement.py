"""Retirement of API-Football, football-data.org and API-Basketball, plus the
Telegram local-calendar date correction for both sports."""

import pytest

import config
import fixture_merger
import lifecycle_storage as lstore
import live_lifecycle
import provider_registry
import telegram_bot
import time_utils

RETIRED = {"api_football", "api_basketball", "football_data_org", "football_data_api"}


def _seed(sport, fixture_id, kickoff_at, stage="TRACKED", league_id=39):
    provider = "espn_soccer" if sport == "football" else "espn_nba"
    if sport == "basketball":
        league_id = 12
    key = f"{provider}:{fixture_id}"
    return lstore.upsert_lifecycle(
        {
            "lifecycle_id": f"{sport}:{key}",
            "sport": sport,
            "canonical_fixture_key": key,
            "provider": provider,
            "provider_fixture_id": str(fixture_id),
            "league_id": league_id,
            "season": 2026,
            "home_team_id": "arsenal",
            "away_team_id": "chelsea",
            "kickoff_at": kickoff_at,
            "stage": stage,
            "provider_status": "NS",
        }
    )


# --------------------------------------------------------------- provider audit
def test_retired_providers_are_not_registered_or_routable():
    for name in RETIRED:
        assert provider_registry.get_provider(name) is None, name
        for context in provider_registry.LIFECYCLE_CONTEXTS:
            assert not provider_registry.supports(name, context, "fixtures", 39)
            assert not provider_registry.supports(name, context, "statistics", 12)


def test_no_field_preference_routes_to_a_retired_provider():
    for table in (fixture_merger.FOOTBALL_FIELD_PREFERENCE, fixture_merger.BASKETBALL_FIELD_PREFERENCE):
        for field, order in table.items():
            assert not (set(order) & RETIRED), f"{field} -> {order}"


def test_verified_acquisition_channels_are_keyless():
    football = {e["provider"] for e in provider_registry.list_providers("football")}
    basketball = {e["provider"] for e in provider_registry.list_providers("basketball")}
    assert {"espn_soccer", "fotmob"} <= football
    assert "espn_nba" in basketball
    for name in ("espn_soccer", "fotmob", "espn_nba"):
        assert provider_registry.get_provider(name)["auth_env"] is None


def test_default_discovery_adapters_are_keyless_only():
    assert set(fixture_merger.default_adapters("football")) == {"espn_soccer", "fotmob"}
    assert set(fixture_merger.default_adapters("basketball")) == {"espn_nba"}


def test_default_provider_never_falls_back_to_a_retired_provider():
    assert live_lifecycle.DEFAULT_PROVIDER == {"football": "espn_soccer", "basketball": "espn_nba"}


def test_legacy_resolver_routes_fail_closed_without_an_explicit_opt_in(monkeypatch):
    import data_resolver

    monkeypatch.delenv(data_resolver.DataResolver.LEGACY_OPT_IN_ENV, raising=False)
    # Constructing the resolver is keyless: historical football acquisition uses
    # only approved keyless providers through get_league_fixtures_page().
    resolver = data_resolver.DataResolver()
    assert resolver is not None

    retired_routes = (
        lambda: resolver.get_fixtures_for_date("2026-12-01"),
        lambda: resolver.get_standings(39, 2026),
        lambda: resolver.get_team_statistics("1", 39, 2026),
        lambda: resolver.get_team_recent_matches("1"),
        lambda: resolver.get_head_to_head("1", "2"),
        lambda: resolver.get_enriched_fixtures([1]),
        lambda: resolver.search_leagues("premier"),
        lambda: resolver.get_league_coverage(39),
        lambda: resolver.raw_debug_call("fixtures", {}),
    )
    for route in retired_routes:
        with pytest.raises(RuntimeError) as excinfo:
            route()
        assert "retired" in str(excinfo.value)

    monkeypatch.setenv(data_resolver.DataResolver.LEGACY_OPT_IN_ENV, "1")
    assert data_resolver.DataResolver()._retired_route_opt_in_enabled() is True


# ------------------------------------------------------------- date behaviour
LATE_KICKOFF = "2026-11-30T23:30:00Z"  # 2026-12-01 00:30 in Africa/Lagos


def test_late_kickoff_is_listed_on_its_local_calendar_date_for_both_sports():
    football = _seed("football", 9101, LATE_KICKOFF)
    game = _seed("basketball", 9201, LATE_KICKOFF)

    local_day = time_utils.local_calendar_date(LATE_KICKOFF).isoformat()
    assert local_day == "2026-12-01"

    football_local = telegram_bot.get_tracked_fixtures_for_date(local_day)
    basketball_local = telegram_bot.get_tracked_basketball_games_for_date(local_day)
    assert [f["fixture"]["id"] for f in football_local] == [9101]
    assert [g["id"] for g in basketball_local] == [9201]

    # The same instant is not on the previous local day.
    assert telegram_bot.get_tracked_fixtures_for_date("2026-11-30") == []
    assert telegram_bot.get_tracked_basketball_games_for_date("2026-11-30") == []
    # The stored instant is unchanged; only its local rendering moves a day.
    for row in (football, game):
        assert time_utils.parse_utc_datetime(row["kickoff_at"]).isoformat() == "2026-11-30T23:30:00+00:00"


def test_both_sports_display_the_local_date_and_time():
    _seed("football", 9102, LATE_KICKOFF)
    _seed("basketball", 9202, LATE_KICKOFF)
    params = {
        "sports": ["football", "basketball"],
        "sport": "football",
        "date": "2026-12-01",
        "date_label": "tomorrow",
        "quantity": 10,
    }
    message = telegram_bot.handle_fixtures_op(params)

    assert "📅" in message and "🏀" in message
    assert message.count("2026-12-01, 00:30 WAT") == 2
    # A raw UTC slice would print 23:30 beside the local date; a UTC label would
    # also contradict the local date.
    assert "23:30" not in message
    assert "UTC" not in message


def test_single_sport_listing_is_unchanged():
    _seed("football", 9103, "2026-12-01T15:00:00Z")
    _seed("basketball", 9203, "2026-12-01T15:00:00Z")

    football_only = telegram_bot.handle_fixtures_op(
        {"sport": "football", "date": "2026-12-01", "date_label": "tomorrow", "quantity": 10}
    )
    assert "📅" in football_only and "🏀" not in football_only
    assert "16:00 WAT" in football_only

    basketball_only = telegram_bot.handle_fixtures_op(
        {"sport": "basketball", "date": "2026-12-01", "date_label": "tomorrow", "quantity": 10}
    )
    assert "🏀" in basketball_only and "📅" not in basketball_only
    assert "16:00 WAT" in basketball_only


def test_retired_provider_lookup_returns_nothing_instead_of_crashing():
    # No adapter exists for a retired provider; the lookup must fail closed.
    assert live_lifecycle._fetch_result("football", "api_football", 123, 39, "2026-12-01T12:00:00Z") is None
    assert live_lifecycle._fetch_result("basketball", "api_basketball", 123, 12, "2026-12-01T12:00:00Z") is None


def test_canonical_ids_are_not_shown_as_team_names():
    assert telegram_bot._display_team("football_team_real_madrid") == "Real Madrid"
    assert telegram_bot._display_team("football_team_39_541") == "Unknown"
    assert telegram_bot._display_team("basketball_12_76ers") == "76ers"
    assert telegram_bot._display_team(None) == "Unknown"


def test_basketball_competition_label_is_nba():
    assert telegram_bot._league_name(12) == "NBA"
    assert telegram_bot._league_name(39) == "Premier League"


def test_empty_listing_does_not_ask_for_a_retired_credential(monkeypatch):
    monkeypatch.setattr(config, "PREDICTION_TIMEZONE", "Africa/Lagos")
    message = telegram_bot.handle_fixtures_op(
        {"sport": "basketball", "date": "2026-12-05", "date_label": "tomorrow", "quantity": 10}
    )
    assert "No tracked basketball games found" in message
    assert "API_BASKETBALL_KEY" not in message
    assert "API_FOOTBALL_KEY" not in message


def test_manual_acquisition_commands_run_on_the_keyless_lifecycle(monkeypatch):
    # Manual prediction and grading must work with no retired credential and
    # must never call API-Basketball. They drive the keyless lifecycle instead.
    monkeypatch.delenv("ENABLE_RETIRED_PROVIDER_RESOLVER", raising=False)
    import basketball_api
    import live_lifecycle
    import main

    calls = []

    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda **kwargs: calls.append(("discover", kwargs))
        or {"discovered": 0, "provider_counts": {}},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **kwargs: calls.append(("prematch", kwargs))
        or {"snapshots_saved": 0, "processed": 0},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "verify_results",
        lambda **kwargs: calls.append(("verify_results", kwargs))
        or {"verified": 0, "stage_failures": []},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "grade",
        lambda **kwargs: calls.append(("grade", kwargs))
        or {"graded": 0, "stage_failures": []},
    )

    def _retired_call(*_args, **_kwargs):
        raise AssertionError("API-Basketball is retired and must never be called")

    monkeypatch.setattr(basketball_api, "get_games_by_date", _retired_call)
    monkeypatch.setattr(basketball_api, "get_game_result", _retired_call)
    monkeypatch.setattr(main.storage, "init_db", lambda: None)
    monkeypatch.setattr(main.storage, "init_basketball_db", lambda: None)

    main.run_daily_basketball("2026-12-01", 1)
    main.run_grading_basketball()

    assert (
        "discover",
        {"sport": "basketball", "horizon_days": 1, "start_date": "2026-11-30"},
    ) in calls
    assert (
        "prematch",
        {"limit": 1, "sport": "basketball", "date_str": "2026-12-01"},
    ) in calls
    assert ("verify_results", {"sport": "basketball"}) in calls
    assert ("grade", {"sport": "basketball"}) in calls


def test_manual_discovery_covers_the_adjacent_scoreboard_date(monkeypatch):
    # A Lagos calendar day starts at the previous UTC date's 23:00Z, and provider
    # scoreboards are labelled by their own (US) date, so a manual run for local
    # day N must discover the N-1 and N scoreboards.
    import main

    windows = []
    monkeypatch.setattr(main.storage, "init_db", lambda: None)
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda **kwargs: windows.append(kwargs)
        or {"discovered": 0, "provider_counts": {}},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **kwargs: {"processed": 0, "snapshots_saved": 0},
    )

    main.run_daily("2026-12-01", limit=1)
    main.run_daily_basketball("2026-12-01", 1)

    assert windows == [
        {"sport": "football", "horizon_days": 1, "start_date": "2026-11-30"},
        {"sport": "basketball", "horizon_days": 1, "start_date": "2026-11-30"},
    ]


def test_retired_provider_diagnostics_refuse_to_run():
    import main

    for command in (
        lambda: main.run_find_league("Premier League"),
        lambda: main.run_check_coverage(39),
        lambda: main.run_raw_debug(39, 2026),
    ):
        with pytest.raises(SystemExit) as excinfo:
            command()
        assert "retired" in str(excinfo.value)


def test_historical_basketball_fallback_is_retired_without_an_opt_in(monkeypatch):
    import historical_sync

    monkeypatch.delenv("ENABLE_RETIRED_PROVIDER_RESOLVER", raising=False)
    assert historical_sync._retired_provider_opt_in() is False

    monkeypatch.setenv("ENABLE_RETIRED_PROVIDER_RESOLVER", "1")
    assert historical_sync._retired_provider_opt_in() is True


def test_historical_basketball_opt_in_is_ignored_in_production(monkeypatch):
    import historical_sync

    monkeypatch.setenv("ENABLE_RETIRED_PROVIDER_RESOLVER", "1")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(config, "ENVIRONMENT", "production", raising=False)

    assert historical_sync._retired_provider_opt_in() is False


def test_retired_resolver_opt_in_is_ignored_in_production(monkeypatch):
    from data_resolver import DataResolver

    monkeypatch.setenv("ENABLE_RETIRED_PROVIDER_RESOLVER", "1")
    monkeypatch.setenv("REQUIRE_NEON", "true")
    monkeypatch.setattr(config, "REQUIRE_NEON", True, raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        DataResolver().get_standings(39, 2026)

    assert "retired" in str(excinfo.value)


def test_league_average_never_reaches_the_retired_standings_route(monkeypatch):
    import main
    from data_resolver import DataResolver

    def _forbidden(*args, **kwargs):
        raise AssertionError("get_league_avg_goals must not call a retired route")

    monkeypatch.setattr(DataResolver, "get_standings", _forbidden)
    main._league_avg_cache.clear()

    assert main.get_league_avg_goals(39, 2026) == config.LEAGUE_AVG_GOALS[39]


def test_workflows_require_no_retired_provider_credentials():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    tokens = (
        "API_FOOTBALL_KEY",
        "API_BASKETBALL_KEY",
        "FOOTBALL_DATA_API_KEY",
        "ENABLE_RETIRED_PROVIDER_RESOLVER",
    )
    for path in sorted(root.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for token in tokens:
            assert token not in text, f"{path.name} still requires {token}"


def test_insufficient_prediction_does_not_label_unknown_provenance_as_retired():
    import main

    result = main._insufficient_prediction(
        {
            "fixture": {"id": 1, "date": "2026-12-02T18:00:00Z"},
            "league": {"id": 39, "season": 2026, "name": "Premier League"},
            "teams": {
                "home": {"id": "arsenal", "name": "Arsenal"},
                "away": {"id": "chelsea", "name": "Chelsea"},
            },
        },
        False,
        "no upstream data",
    )
    assert result["provenance"]["provider"] not in RETIRED
