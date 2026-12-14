import pytest

import config
import data_resolver
import main


@pytest.fixture
def football_fixture():
    return {
        "fixture": {
            "id": 123,
            "date": "2026-09-28T15:00:00+00:00",
            "status": {
                "short": "NS",
                "elapsed": None,
            },
        },
        "teams": {
            "home": {
                "id": 1,
                "name": "Home FC",
            },
            "away": {
                "id": 2,
                "name": "Away FC",
            },
        },
        "league": {
            "id": 39,
            "name": "Premier League",
            "season": 2026,
        },
        "goals": {
            "home": None,
            "away": None,
        },
    }


def team_stats():
    return {
        "fixtures": {
            "played": {
                "total": 10,
            }
        },
        "goals": {
            "for": {
                "average": {
                    "total": 1.6,
                }
            },
            "against": {
                "average": {
                    "total": 1.0,
                }
            },
        },
        "cards": {
            "yellow": {
                "0-15": {
                    "total": 4,
                },
                "16-30": {
                    "total": 5,
                },
            }
        },
    }


def recent_matches(team_id):
    other = 99 if team_id == 1 else 98

    return [
        {
            "fixture": {"id": 1001, "date": "2024-01-10T15:00:00+00:00", "status": {"short": "FT"}},
            "teams": {
                "home": {
                    "id": team_id,
                    "name": "Home FC" if team_id == 1 else "Away FC",
                },
                "away": {
                    "id": other,
                    "name": f"Opponent {other}",
                },
            },
            "goals": {
                "home": 2,
                "away": 1,
            },
        },
        {
            "fixture": {"id": 1002, "date": "2024-01-12T15:00:00+00:00", "status": {"short": "FT"}},
            "teams": {
                "home": {
                    "id": other,
                    "name": f"Opponent {other}",
                },
                "away": {
                    "id": team_id,
                    "name": "Home FC" if team_id == 1 else "Away FC",
                },
            },
            "goals": {
                "home": 0,
                "away": 1,
            },
        },
    ]


def h2h_matches():
    return [
        {
            "fixture": {"id": 2001, "date": "2024-01-10T15:00:00+00:00", "status": {"short": "FT"}},
            "teams": {
                "home": {
                    "id": 1,
                    "name": "Home FC",
                },
                "away": {
                    "id": 2,
                    "name": "Away FC",
                },
            },
            "goals": {
                "home": 2,
                "away": 0,
            },
        },
        {
            "fixture": {"id": 2002, "date": "2024-01-12T15:00:00+00:00", "status": {"short": "FT"}},
            "teams": {
                "home": {
                    "id": 2,
                    "name": "Away FC",
                },
                "away": {
                    "id": 1,
                    "name": "Home FC",
                },
            },
            "goals": {
                "home": 1,
                "away": 1,
            },
        },
    ]


def patch_prediction_dependencies(monkeypatch):
    import team_identity
    team_identity.bootstrap_historical_team_identity("Home FC", "api_football", 1, league_id=39)
    team_identity.bootstrap_historical_team_identity("Away FC", "api_football", 2, league_id=39)
    team_identity.bootstrap_historical_team_identity("Opponent 99", "api_football", 99, league_id=39)
    team_identity.bootstrap_historical_team_identity("Opponent 98", "api_football", 98, league_id=39)

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_team_statistics",
        lambda team_id, league_id, season, **kwargs:
        team_stats(),
    )

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_recent_form",
        lambda team_id, last, **kwargs:
        recent_matches(team_id),
    )

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_head_to_head",
        lambda home_id, away_id, last, **kwargs:
        h2h_matches(),
    )

    monkeypatch.setattr("football_data_api.get_competition_matches", lambda *a, **kw: [])
    monkeypatch.setattr("football_data_api.get_competition_standings", lambda *a, **kw: [])
    monkeypatch.setattr("soccerdata_provider.get_match_history_games", lambda *a, **kw: ("SOURCE_NOT_AVAILABLE", [], {}))
    monkeypatch.setattr("soccerdata_provider.get_sofascore_historical_games", lambda *a, **kw: ("SOURCE_NOT_AVAILABLE", [], {}))



# ----------------------------------------------------------------------
# Prediction engine / production path
# ----------------------------------------------------------------------

def test_production_prediction_obtains_pre_match_elo_from_canonical_identities(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(monkeypatch)

    snapshot_called = {}

    def mock_fixture_elo_snapshot(fixtures, home_team_id, away_team_id, cutoff, **kwargs):
        snapshot_called["home_team_id"] = home_team_id
        snapshot_called["away_team_id"] = away_team_id
        snapshot_called["canonical_home_id"] = kwargs.get("canonical_home_id")
        snapshot_called["canonical_away_id"] = kwargs.get("canonical_away_id")
        return {
            "cutoff": cutoff,
            "home_team_id": home_team_id,
            "away_team_id": away_team_id,
            "home_rating": 1550.0,
            "away_rating": 1450.0,
        }

    monkeypatch.setattr(main.historical_elo, "fixture_elo_snapshot", mock_fixture_elo_snapshot)

    def fail_get_team_rating(*args, **kwargs):
        pytest.fail("storage.get_team_rating called instead of canonical historical_elo snapshot!")

    monkeypatch.setattr(main.storage, "get_team_rating", fail_get_team_rating)

    main.predict_fixture(football_fixture, 1.35)

    assert snapshot_called.get("canonical_home_id") is not None
    assert snapshot_called.get("canonical_away_id") is not None


def test_predict_fixture_uses_shared_prediction_engine(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    called = {}

    original = (
        main.prediction_engine
        .predict_from_features
    )

    def wrapped(
        features,
        elo_probabilities=None,
        elo_weight=None,
        **kwargs,
    ):
        called["features"] = features
        called["elo"] = elo_probabilities
        called["weight"] = elo_weight

        return original(
            features,
            elo_probabilities,
            elo_weight,
            **kwargs,
        )

    monkeypatch.setattr(
        main.prediction_engine,
        "predict_from_features",
        wrapped,
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert result["insufficient_data"] is False

    assert (
        called["features"]
        ["league_avg_goals"]
        == 1.35
    )

    assert called["elo"] is not None

    assert (
        called["weight"]
        == config.ELO_BLEND_WEIGHT
    )


def test_production_does_not_use_legacy_backtest_prediction_helpers(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    def fail(*args, **kwargs):
        raise AssertionError(
            "Legacy backtest prediction "
            "helper was called."
        )

    monkeypatch.setattr(
        main.backtest,
        "estimate_expected_goals_from_stats",
        fail,
    )

    monkeypatch.setattr(
        main.backtest,
        "estimate_recent_form_goals",
        fail,
    )

    monkeypatch.setattr(
        main.backtest,
        "estimate_head_to_head_goals",
        fail,
    )

    monkeypatch.setattr(
        main.backtest,
        "blend_three",
        fail,
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert result["insufficient_data"] is False


def test_production_preserves_supported_markets_and_cards(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    markets = result["markets"]

    assert "match_result" in markets
    assert "double_chance" in markets
    assert "over_under" in markets
    assert "btts" in markets
    assert "team_goals" in markets
    assert "top_scorelines" in markets
    assert "cards" in markets

    assert (
        "over_4_5"
        in markets["over_under"]
    )

    assert (
        "over_5_5"
        in markets["over_under"]
    )

    assert (
        "home_over_2_5"
        in markets["team_goals"]
    )


def test_missing_one_season_team_is_insufficient(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(monkeypatch)
    monkeypatch.setattr(
        data_resolver.api_football,
        "get_team_statistics",
        lambda team_id, league_id, season:
        team_stats()
        if team_id == 1
        else {},
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert (
        result["insufficient_data"]
        is True
    )

    assert result["markets"] is None


def test_missing_recent_history_is_insufficient(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(monkeypatch)
    monkeypatch.setattr(
        data_resolver.api_football,
        "get_recent_form",
        lambda team_id, last, **kwargs: [],
    )

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_head_to_head",
        lambda home_id, away_id, last: [],
    )

    monkeypatch.setattr(
        main.storage,
        "get_team_rating",
        lambda team_id: 1500.0,
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert (
        result["insufficient_data"]
        is True
    )


def test_live_path_remains_separate(
    monkeypatch,
    football_fixture,
):
    live_fixture = dict(
        football_fixture
    )

    live_fixture["fixture"] = dict(
        football_fixture["fixture"]
    )

    live_fixture["fixture"]["status"] = {
        "short": "2H",
        "elapsed": 67,
    }

    live_fixture["goals"] = {
        "home": 1,
        "away": 0,
    }

    patch_prediction_dependencies(
        monkeypatch
    )

    called = {}

    def fake_live(
        home_xg,
        away_xg,
        elapsed,
        status,
        home_goals,
        away_goals,
    ):
        called["args"] = (
            home_xg,
            away_xg,
            elapsed,
            status,
            home_goals,
            away_goals,
        )

        return {
            "is_live": True,
            "minutes_elapsed": elapsed,
            "minutes_remaining_estimate": 23,
            "current_score": {
                "home": home_goals,
                "away": away_goals,
            },
            "expected_additional_goals": {
                "home": 0.5,
                "away": 0.3,
            },
            "match_result": {
                "home_win": 0.60,
                "draw": 0.25,
                "away_win": 0.15,
            },
            "over_under": {
                "over_2_5": 0.55,
                "under_2_5": 0.45,
            },
            "btts": {
                "yes": 0.50,
                "no": 0.50,
            },
            "top_scorelines": [
                {
                    "score": "1-0",
                    "probability": 0.20,
                }
            ],
        }

    monkeypatch.setattr(
        main.live_model,
        "live_market_probabilities",
        fake_live,
    )

    result = main.predict_fixture(
        live_fixture,
        1.35,
    )

    assert result["is_live"] is True
    assert "args" in called
    assert "cards" not in result["markets"]


def test_main_imports_successfully():
    import main as test_import
    assert hasattr(test_import, "predict_fixture")
    assert hasattr(test_import, "run_grading_basketball")


def test_run_grading_basketball_delegates_to_the_keyless_lifecycle(monkeypatch):
    import live_lifecycle

    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )

    calls = []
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

    main.run_grading_basketball()
    assert calls == [
        ("verify_results", {"sport": "basketball"}),
        ("grade", {"sport": "basketball"}),
    ]


def test_predict_fixture_live_with_valid_scores(monkeypatch, football_fixture):
    live_fixture = dict(football_fixture)
    live_fixture["fixture"] = dict(football_fixture["fixture"])
    live_fixture["fixture"]["status"] = {"short": "1H", "elapsed": 30}
    live_fixture["goals"] = {"home": 2, "away": 1}

    patch_prediction_dependencies(monkeypatch)

    called_args = {}
    def fake_live(home_xg, away_xg, elapsed, status, home_goals, away_goals):
        called_args["home_goals"] = home_goals
        called_args["away_goals"] = away_goals
        return {
            "is_live": True,
            "match_result": {"home_win": 0.7, "draw": 0.2, "away_win": 0.1},
        }

    monkeypatch.setattr(main.live_model, "live_market_probabilities", fake_live)

    result = main.predict_fixture(live_fixture, 1.35)
    assert result["is_live"] is True
    assert called_args["home_goals"] == 2
    assert called_args["away_goals"] == 1


def test_predict_fixture_live_with_invalid_scores_refuses_the_prediction(monkeypatch, football_fixture):
    live_fixture = dict(football_fixture)
    live_fixture["fixture"] = dict(football_fixture["fixture"])
    live_fixture["fixture"]["status"] = {"short": "1H", "elapsed": 30}
    live_fixture["goals"] = {"home": None, "away": "invalid"}

    patch_prediction_dependencies(monkeypatch)

    called_args = {}
    def fake_live(home_xg, away_xg, elapsed, status, home_goals, away_goals):
        called_args["home_goals"] = home_goals
        called_args["away_goals"] = away_goals
        return {
            "is_live": True,
            "match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2},
        }

    monkeypatch.setattr(main.live_model, "live_market_probabilities", fake_live)

    # A live fixture without a trustworthy current score must not be labelled
    # 0-0: the prediction refuses instead of inventing a match state.
    with pytest.raises(ValueError):
        main.predict_fixture(live_fixture, 1.35)
    assert called_args == {}


def test_odds_are_only_fetched_when_requested(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    calls = []

    monkeypatch.setattr(
        main.odds_api,
        "get_odds_for_match",
        lambda *args:
        calls.append(args)
        or {
            "bookmakers_counted": 1,
        },
    )

    without_odds = main.predict_fixture(
        football_fixture,
        1.35,
        fetch_odds=False,
    )

    assert (
        without_odds["odds_comparison"]
        is None
    )

    assert calls == []

    with_odds = main.predict_fixture(
        football_fixture,
        1.35,
        fetch_odds=True,
    )

    assert (
        with_odds["odds_comparison"]
        == {
            "bookmakers_counted": 1,
        }
    )

    assert len(calls) == 1


# ----------------------------------------------------------------------
# Card-data integrity
# ----------------------------------------------------------------------

def test_missing_card_data_does_not_create_fabricated_cards_market(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    def stats_without_cards():
        stats = team_stats()
        stats.pop("cards")
        return stats

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_team_statistics",
            lambda team_id, league_id, season, **kwargs:
        stats_without_cards(),
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert (
        "cards"
        not in result["markets"]
    )


def test_estimate_avg_cards_returns_none_when_missing():
    stats = team_stats()
    stats.pop("cards")

    assert (
        main._estimate_avg_cards(stats)
        is None
    )


def test_estimate_avg_cards_returns_observed_average():
    result = main._estimate_avg_cards(
        team_stats()
    )

    assert result == pytest.approx(
        0.9
    )


def test_estimate_avg_cards_rejects_invalid_values():
    stats = team_stats()

    stats["cards"]["yellow"]["0-15"][
        "total"
    ] = -1

    assert (
        main._estimate_avg_cards(stats)
        is None
    )


# ----------------------------------------------------------------------
# Safest candidates
# ----------------------------------------------------------------------

def test_safest_candidates_include_all_generated_goal_markets():
    markets = {
        "match_result": {
            "home_win": 0.50,
            "draw": 0.20,
            "away_win": 0.30,
        },
        "double_chance": {
            "home_or_draw": 0.70,
            "away_or_draw": 0.50,
            "home_or_away": 0.80,
        },
        "over_under": {
            "over_1_5": 0.80,
            "under_1_5": 0.20,
            "over_2_5": 0.60,
            "under_2_5": 0.40,
            "over_3_5": 0.40,
            "under_3_5": 0.60,
            "over_4_5": 0.20,
            "under_4_5": 0.80,
            "over_5_5": 0.10,
            "under_5_5": 0.90,
        },
        "btts": {
            "yes": 0.55,
            "no": 0.45,
        },
        "team_goals": {
            "home_over_0_5": 0.80,
            "home_under_0_5": 0.20,
            "home_over_1_5": 0.60,
            "home_under_1_5": 0.40,
            "home_over_2_5": 0.30,
            "home_under_2_5": 0.70,
            "away_over_0_5": 0.70,
            "away_under_0_5": 0.30,
            "away_over_1_5": 0.40,
            "away_under_1_5": 0.60,
            "away_over_2_5": 0.20,
            "away_under_2_5": 0.80,
        },
        "cards": {
            "over_line": 3.5,
            "over": 0.50,
            "under": 0.50,
        },
    }

    candidates = (
        main.build_football_safest_candidates(
            markets
        )
    )

    labels = {
        label
        for label, _ in candidates
    }

    assert "Over 4 5" in labels
    assert "Under 5 5" in labels
    assert "Home Over 2 5" in labels
    assert "Away Under 2 5" in labels
    assert "Over 3.5 Cards" in labels


# ----------------------------------------------------------------------
# CLI validation
# ----------------------------------------------------------------------

def test_validate_date_string_accepts_valid_date():
    assert (
        main.validate_date_string(
            "2026-09-28"
        )
        == "2026-09-28"
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "2026-9-28",
        "28-09-2026",
        "2026-02-30",
        "not-a-date",
    ],
)
def test_validate_date_string_rejects_invalid_dates(
    value,
):
    with pytest.raises(ValueError):
        main.validate_date_string(value)


@pytest.mark.parametrize(
    "value",
    [
        0,
        -1,
        -10,
        True,
        False,
    ],
)
def test_validate_positive_int_rejects_non_positive_values(
    value,
):
    with pytest.raises(ValueError):
        main.validate_positive_int(
            value,
            "limit",
        )


@pytest.mark.parametrize(
    "value",
    [
        1,
        5,
        20,
    ],
)
def test_validate_positive_int_accepts_positive_values(
    value,
):
    assert (
        main.validate_positive_int(
            value,
            "limit",
        )
        == value
    )


def test_validate_allowed_league_accepts_configured_league():
    league_id = (
        config.ALLOWED_LEAGUE_IDS[0]
    )

    assert (
        main.validate_allowed_league(
            league_id
        )
        == league_id
    )


def test_validate_allowed_league_rejects_unconfigured_league():
    disallowed = next(
        (
            value
            for value in range(1, 1000)
            if value
            not in config.ALLOWED_LEAGUE_IDS
        ),
        None,
    )

    assert disallowed is not None

    with pytest.raises(ValueError):
        main.validate_allowed_league(
            disallowed
        )


def test_run_daily_rejects_disallowed_explicit_league(
    monkeypatch,
):
    called = {
        "api": False,
    }

    def fail_if_called(*args, **kwargs):
        called["api"] = True
        raise AssertionError(
            "Fixture API should not be called "
            "for a disallowed league."
        )

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_fixtures_by_date",
        fail_if_called,
    )

    with pytest.raises(ValueError):
        main.run_daily(
            "2026-09-28",
            league_id=999999,
        )

    assert called["api"] is False


def test_run_daily_rejects_invalid_date(
    monkeypatch,
):
    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )

    with pytest.raises(ValueError):
        main.run_daily(
            "2026-02-30"
        )


def test_run_daily_rejects_non_positive_limit(
    monkeypatch,
):
    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )

    with pytest.raises(ValueError):
        main.run_daily(
            "2026-09-28",
            limit=0,
        )


def test_run_daily_does_not_hide_programming_errors(
    monkeypatch,
):
    import live_lifecycle

    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda **kwargs: {"discovered": 0, "provider_counts": {}},
    )

    def programming_error(*args, **kwargs):
        raise RuntimeError(
            "unexpected programming failure"
        )

    # An unexpected failure inside the lifecycle is a programming error and must
    # surface instead of being reported as an ordinary skipped fixture.
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        programming_error,
    )

    with pytest.raises(RuntimeError):
        main.run_daily(
            "2026-09-28"
        )


# ----------------------------------------------------------------------
# Cleanup safety
# ----------------------------------------------------------------------

def test_cleanup_requires_explicit_confirmation(
    monkeypatch,
):
    called = {
        "cleanup": False,
    }

    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )

    def cleanup(*args, **kwargs):
        called["cleanup"] = True
        return 1, 1

    monkeypatch.setattr(
        main.storage,
        "cleanup_non_target_leagues",
        cleanup,
    )

    main.run_cleanup(confirm=False)

    assert called["cleanup"] is False


def test_cleanup_runs_only_after_confirmation(
    monkeypatch,
):
    called = {
        "cleanup": False,
    }

    monkeypatch.setattr(
        main.storage,
        "init_db",
        lambda: None,
    )

    def cleanup(*args, **kwargs):
        called["cleanup"] = True
        return 1, 2

    monkeypatch.setattr(
        main.storage,
        "cleanup_non_target_leagues",
        cleanup,
    )

    main.run_cleanup(confirm=True)

    assert called["cleanup"] is True

# ----------------------------------------------------------------------
# Production feature-unit integrity
# ----------------------------------------------------------------------

def test_current_team_feature_uses_per_match_averages():
    stats = team_stats()

    stats["fixtures"]["played"]["total"] = 10

    stats["goals"]["for"]["average"]["total"] = 1.6
    stats["goals"]["against"]["average"]["total"] = 1.0

    result = main._current_team_feature(
        stats,
        "Home FC",
    )

    assert result == {
        "matches": 10,
        "goals_for": pytest.approx(1.6),
        "goals_against": pytest.approx(1.0),
        "source": "Home FC",
    }

    # Critical regression guard:
    # These must NOT become 16.0 and 10.0.
    assert result["goals_for"] != 16.0
    assert result["goals_against"] != 10.0


def test_recent_feature_uses_average_goals_per_match(
    monkeypatch,
):
    import team_identity
    team_identity.bootstrap_historical_team_identity("Team 1", "api_football", 1)

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_recent_form",
        lambda team_id, last, **kwargs: [
            {
                "fixture": {"id": 101, "date": "2024-01-10T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 1},
                    "away": {"id": 99},
                },
                "goals": {
                    "home": 2,
                    "away": 1,
                },
            },
            {
                "fixture": {"id": 102, "date": "2024-01-12T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 99},
                    "away": {"id": 1},
                },
                "goals": {
                    "home": 0,
                    "away": 1,
                },
            },
            {
                "fixture": {"id": 103, "date": "2024-01-14T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 1},
                    "away": {"id": 98},
                },
                "goals": {
                    "home": 3,
                    "away": 2,
                },
            },
        ],
    )

    result = main._recent_feature(
        team_id=1,
        last=8,
    )

    assert result["matches"] == 3

    # GF = (2 + 1 + 3) / 3 = 2.0
    assert result["goals_for"] == pytest.approx(2.0)

    # GA = (1 + 0 + 2) / 3 = 1.0
    assert result["goals_against"] == pytest.approx(1.0)

    # Regression guard against returning cumulative totals.
    assert result["goals_for"] != 6.0
    assert result["goals_against"] != 3.0


def test_h2h_feature_uses_average_goals_per_meeting(
    monkeypatch,
):
    import team_identity
    team_identity.bootstrap_historical_team_identity("Team 1", "api_football", 1)
    team_identity.bootstrap_historical_team_identity("Team 2", "api_football", 2)

    monkeypatch.setattr(
        data_resolver.api_football,
        "get_head_to_head",
        lambda home_id, away_id, last, **kwargs: [
            {
                "fixture": {"id": 201, "date": "2024-01-10T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 1},
                    "away": {"id": 2},
                },
                "goals": {
                    "home": 2,
                    "away": 0,
                },
            },
            {
                "fixture": {"id": 202, "date": "2024-01-12T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 2},
                    "away": {"id": 1},
                },
                "goals": {
                    "home": 1,
                    "away": 1,
                },
            },
            {
                "fixture": {"id": 203, "date": "2024-01-14T15:00:00+00:00", "status": {"short": "FT"}},
                "teams": {
                    "home": {"id": 1},
                    "away": {"id": 2},
                },
                "goals": {
                    "home": 3,
                    "away": 1,
                },
            },
        ],
    )

    result = main._h2h_feature(
        home_id=1,
        away_id=2,
        last=6,
    )

    assert result["meetings"] == 3

    # Requested home team's perspective:
    # GF = (2 + 1 + 3) / 3 = 2.0
    # GA = (0 + 1 + 1) / 3 = 2/3
    assert result["goals_for"] == pytest.approx(2.0)
    assert result["goals_against"] == pytest.approx(
        2 / 3
    )

    # Regression guard against cumulative totals.
    assert result["goals_for"] != 6.0
    assert result["goals_against"] != 2.0


def test_prediction_engine_receives_average_based_production_features(
    monkeypatch,
    football_fixture,
):
    patch_prediction_dependencies(
        monkeypatch
    )

    captured = {}

    def fake_predict_from_features(
        features,
        elo_probabilities=None,
        elo_weight=None,
        **kwargs,
    ):
        captured["features"] = features

        return {
            "markets": {
                "match_result": {
                    "home_win": 0.50,
                    "draw": 0.25,
                    "away_win": 0.25,
                },
                "double_chance": {
                    "home_or_draw": 0.75,
                    "away_or_draw": 0.50,
                    "home_or_away": 0.75,
                },
                "over_under": {
                    "over_1_5": 0.70,
                    "under_1_5": 0.30,
                    "over_2_5": 0.55,
                    "under_2_5": 0.45,
                    "over_3_5": 0.35,
                    "under_3_5": 0.65,
                    "over_4_5": 0.20,
                    "under_4_5": 0.80,
                    "over_5_5": 0.10,
                    "under_5_5": 0.90,
                },
                "btts": {
                    "yes": 0.55,
                    "no": 0.45,
                },
                "team_goals": {
                    "home_over_0_5": 0.80,
                    "home_under_0_5": 0.20,
                    "home_over_1_5": 0.60,
                    "home_under_1_5": 0.40,
                    "home_over_2_5": 0.35,
                    "home_under_2_5": 0.65,
                    "away_over_0_5": 0.70,
                    "away_under_0_5": 0.30,
                    "away_over_1_5": 0.40,
                    "away_under_1_5": 0.60,
                    "away_over_2_5": 0.20,
                    "away_under_2_5": 0.80,
                },
                "top_scorelines": [
                    {
                        "score": "1-0",
                        "probability": 0.20,
                    }
                ],
            },
        }

    monkeypatch.setattr(
        main.prediction_engine,
        "predict_from_features",
        fake_predict_from_features,
    )

    result = main.predict_fixture(
        football_fixture,
        1.35,
    )

    assert result["insufficient_data"] is False

    features = captured["features"]

    # Season statistics supplied by team_stats():
    # Home: 1.6 / 1.0
    # Away: 1.6 / 1.0
    assert features["home_attack"] > 0
    assert features["home_defence"] > 0
    assert features["away_attack"] > 0
    assert features["away_defence"] > 0

    # Most importantly, the production path must not be passing
    # cumulative totals such as 16.0 or 10.0 into the engine.
    assert features["home_attack"] < 20
    assert features["home_defence"] < 20
    assert features["away_attack"] < 20
    assert features["away_defence"] < 20


def test_predict_fixture_bounds_historical_simulation_ledger(
    monkeypatch,
    football_fixture,
):
    import main
    import historical_simulation_ledger

    patch_prediction_dependencies(monkeypatch)

    monkeypatch.setattr(
        main.time_utils,
        "format_utc_iso",
        lambda _dt: "2026-01-01T00:00:00+00:00",
    )

    calls = {}

    def fake_get_records(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = dict(kwargs)
        return []

    monkeypatch.setattr(
        historical_simulation_ledger,
        "get_records",
        fake_get_records,
    )

    result = main.predict_fixture(football_fixture, 1.35)

    assert result["insufficient_data"] is False
    assert calls["kwargs"].get("sport") == "football"
    assert (
        calls["kwargs"].get("before")
        == "2026-01-01T00:00:00+00:00"
    )
