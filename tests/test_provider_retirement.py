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


def test_legacy_resolver_fails_closed_without_an_explicit_opt_in(monkeypatch):
    import data_resolver

    monkeypatch.delenv(data_resolver.DataResolver.LEGACY_OPT_IN_ENV, raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        data_resolver.DataResolver()
    assert "retired" in str(excinfo.value)

    monkeypatch.setenv(data_resolver.DataResolver.LEGACY_OPT_IN_ENV, "1")
    assert data_resolver.DataResolver() is not None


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


def test_legacy_basketball_cli_paths_fail_closed_without_opt_in(monkeypatch):
    # API-Basketball is retired from active operations. The legacy CLI entry
    # points must refuse to run rather than quietly reaching the retired API.
    monkeypatch.delenv("ENABLE_RETIRED_PROVIDER_RESOLVER", raising=False)
    import main

    assert main._retired_provider_opt_in_enabled() is False
    with pytest.raises(SystemExit):
        main.run_daily_basketball("2026-12-01", 1)
    with pytest.raises(SystemExit):
        main.run_grading_basketball()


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
