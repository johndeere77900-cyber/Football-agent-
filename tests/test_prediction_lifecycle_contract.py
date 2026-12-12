"""Focused contracts for prediction freshness, lifecycle routing and one picker.

Each test below pins a defect that was observed in production:

* a stored PRE_MATCH snapshot was still offered as a current prediction after
  its fixture had kicked off (Heerenveen vs SC Cambuur, snapshot 74);
* a snapshot taken for a different kickoff could be attached to a fixture by
  provider id alone;
* NBA ``TBD`` placeholders were resolved like real teams on every cycle;
* ESPN Europa League spellings ("RB Salzburg", "Sparta Prague") failed to
  resolve to the canonical team that already existed;
* the backtest reimplemented the production selector's gate and ranking.
"""

import datetime as dt

import pytest

import config
import live_lifecycle
import market_intelligence as mi
import multi_market_backtest as mmb
import storage
import telegram_bot
import team_identity


NOW = dt.datetime(2026, 12, 6, 13, 54, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "lifecycle.db"))
    monkeypatch.setattr(config, "NEON_DATABASE_URL", None)
    monkeypatch.setattr(config, "REQUIRE_NEON", False)
    monkeypatch.setattr(config, "ENVIRONMENT", "development")
    storage.init_db()
    team_identity.begin_resolution_scope()
    yield
    team_identity.end_resolution_scope()


def _row(**overrides):
    row = {
        "sport": "football",
        "provider_fixture_id": "401875524",
        "kickoff_at": "2026-12-06T11:15:00+00:00",
        "provider_status": "NS",
        "stage": "PREMATCH_SNAPSHOT_SAVED",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Lifecycle routing
# ---------------------------------------------------------------------------

def test_kickoff_in_the_past_is_not_an_upcoming_fixture():
    assert telegram_bot._fixture_lifecycle_state(_row(), NOW) == "IN_PLAY"


def test_a_verified_final_result_is_finished_not_upcoming():
    row = _row(provider_status="FT", stage="HISTORICAL_RECORD_UPDATED")
    assert telegram_bot._fixture_lifecycle_state(row, NOW) == "FINISHED"


def test_a_future_kickoff_is_upcoming():
    row = _row(kickoff_at="2026-12-06T18:00:00+00:00")
    assert telegram_bot._fixture_lifecycle_state(row, NOW) == "UPCOMING"


def test_a_postponed_fixture_is_never_predicted_as_upcoming():
    row = _row(kickoff_at="2026-12-06T18:00:00+00:00", provider_status="PST")
    assert telegram_bot._fixture_lifecycle_state(row, NOW) == "POSTPONED"


def test_an_unresolved_status_long_after_kickoff_is_reported_unknown():
    row = _row(kickoff_at="2026-12-06T00:00:00+00:00")
    assert telegram_bot._fixture_lifecycle_state(row, NOW) == "UNKNOWN"


# ---------------------------------------------------------------------------
# Snapshot association and freshness
# ---------------------------------------------------------------------------

def test_snapshot_for_a_different_kickoff_is_not_attached(monkeypatch):
    snapshots = [
        {"id": 9, "prediction_context": "PRE_MATCH", "kickoff_at": "2026-12-02T18:00:00+00:00"},
    ]
    monkeypatch.setattr(
        storage, "get_prediction_snapshots", lambda **_: list(snapshots)
    )
    row = _row(kickoff_at="2026-12-06T11:15:00+00:00")
    assert telegram_bot._lifecycle_snapshot(row) is None


def test_snapshot_for_the_same_kickoff_is_attached(monkeypatch):
    snapshots = [
        {"id": 74, "prediction_context": "PRE_MATCH", "kickoff_at": "2026-12-06T11:15Z"},
    ]
    monkeypatch.setattr(
        storage, "get_prediction_snapshots", lambda **_: list(snapshots)
    )
    row = _row(kickoff_at="2026-12-06T11:15:00+00:00")
    assert (telegram_bot._lifecycle_snapshot(row) or {}).get("id") == 74


def test_a_snapshot_older_than_the_configured_horizon_is_stale():
    # The display horizon is 24 hours: a prediction from the previous afternoon
    # is still current, but a multi-day-old snapshot (the Venezia-Sassuolo
    # incident, snapshot 103) is not.
    snapshot = {"prediction_timestamp": "2026-12-06T01:24:07+00:00"}
    fresh = telegram_bot._snapshot_freshness(snapshot, NOW)
    assert fresh["state"] == "FRESH"

    for old_timestamp in ("2026-12-05T12:24:07+00:00", "2026-12-01T10:26:21+00:00"):
        stale = telegram_bot._snapshot_freshness(
            {"prediction_timestamp": old_timestamp}, NOW
        )
        assert stale["state"] == "STALE_SNAPSHOT"
    assert stale["max_age_hours"] == pytest.approx(config.PREMATCH_SNAPSHOT_MAX_AGE_HOURS)
    assert config.PREMATCH_SNAPSHOT_MAX_AGE_HOURS == pytest.approx(24.0)


def test_an_empty_selection_is_reported_as_missing_not_as_an_abstention():
    text = telegram_bot.format_prediction_concise(
        {
            "home_team": "Heerenveen",
            "away_team": "SC Cambuur",
            "markets": {"match_result": {"home_win": 0.5, "draw": 0.25, "away_win": 0.25}},
            "market_selection": {},
        },
        sport="football",
    )
    assert "SELECTION NOT RECORDED" in text
    assert "no market passed the selection threshold" not in text


def test_a_returned_prediction_is_never_followed_by_a_no_fixtures_line(monkeypatch):
    diagnostics = {
        "discovery": {},
        "prematch": {},
        "lifecycle": {},
        "unsnapshotted": [],
        "in_play": [],
        "finished": [],
        "stale": [],
        "postponed": [],
        "unknown": [],
        "tracked_names": [],
        "counts": {"upcoming": 1},
    }
    monkeypatch.setattr(
        telegram_bot,
        "_lifecycle_predictions",
        lambda *a, **k: (
            [{"prediction": {"home_team": "A", "away_team": "B", "markets": {}}}],
            diagnostics,
        ),
    )
    text = telegram_bot._predict_reply("football", "2026-12-06", "today", 1, None, False)
    assert "No football fixture was tracked" not in text
    assert "no fixtures" not in text.lower()


def test_a_lifecycle_exclusion_is_explained_when_no_prediction_is_returned(monkeypatch):
    diagnostics = {
        "discovery": {},
        "prematch": {},
        "lifecycle": {},
        "unsnapshotted": [],
        "in_play": [
            {
                "fixture_id": "1",
                "home": "Heerenveen",
                "away": "SC Cambuur",
                "kickoff_at": "2026-12-06T11:15:00+00:00",
                "status": "FT",
                "stage": "LIVE",
                "snapshot_id": 74,
                "prediction_timestamp": "2026-12-01T10:24:07+00:00",
            }
        ],
        "finished": [],
        "stale": [],
        "postponed": [],
        "unknown": [],
        "tracked_names": [],
        "counts": {"in_play": 1},
    }
    monkeypatch.setattr(
        telegram_bot, "_lifecycle_predictions", lambda *a, **k: ([], diagnostics)
    )
    text = telegram_bot._predict_reply("football", "2026-12-06", "today", 1, None, False)
    assert "In play now" in text
    assert "No football fixture was tracked" not in text


# ---------------------------------------------------------------------------
# Placeholder participants
# ---------------------------------------------------------------------------

def test_placeholder_participants_are_recognised():
    assert live_lifecycle._participant_is_placeholder("TBD", "-1")
    assert live_lifecycle._participant_is_placeholder("", "-2")
    assert not live_lifecycle._participant_is_placeholder("Boston Celtics", "2")
    assert not live_lifecycle._participant_is_placeholder("Toronto Raptors", 28)


def test_a_placeholder_fixture_is_deferred_without_identity_work(monkeypatch):
    game = {
        "id": "401900001",
        "date": "2026-12-06T23:00Z",
        "league": {"id": 12, "season": 2026},
        "teams": {
            "home": {"id": "-1", "name": "TBD"},
            "away": {"id": "-2", "name": "TBD"},
        },
        "provider_provenance": {"provider": "espn_nba"},
        "status": {"short": "NS"},
    }
    resolved = []
    monkeypatch.setattr(
        live_lifecycle, "_canonical_team_id", lambda *a, **k: resolved.append(a) or None
    )
    row = live_lifecycle._persist_deferred_placeholder(
        live_lifecycle._basketball_identity(game), "basketball", "2026-12-06"
    )
    assert row["stage"] == "DISCOVERED"
    assert row["home_team_id"] is None and row["away_team_id"] is None
    assert row["error_class"] == "deferred_placeholder_participant"
    # Deferral must not attempt canonical identity resolution at all.
    assert resolved == []


def test_a_placeholder_never_downgrades_an_already_resolved_fixture(monkeypatch):
    existing = {
        "lifecycle_id": "football:espn_soccer:1",
        "sport": "football",
        "canonical_fixture_key": "espn_soccer:1",
        "provider_fixture_id": "1",
        "home_team_id": "football_team_a",
        "away_team_id": "football_team_b",
        "kickoff_at": "2026-12-06T11:15Z",
        "stage": "PREMATCH_SNAPSHOT_SAVED",
    }
    storage_record = live_lifecycle.lstore.upsert_lifecycle(
        {**existing, "provider": "espn_soccer", "league_id": 88, "season": 2026}
    )
    live_lifecycle.lstore.update_lifecycle(
        storage_record["lifecycle_id"], stage="PREMATCH_SNAPSHOT_SAVED"
    )
    row = live_lifecycle._persist_deferred_placeholder(
        {
            "provider": "espn_soccer",
            "provider_fixture_id": "1",
            "league_id": 88,
            "home_name": "TBD",
            "away_name": "TBD",
            "status": "NS",
        },
        "football",
        "2026-12-06",
    )
    assert row["stage"] == "PREMATCH_SNAPSHOT_SAVED"
    assert row["home_team_id"] == "football_team_a"


# ---------------------------------------------------------------------------
# Identity resolution: evidenced ESPN Europa League spellings
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "name,expected",
    [
        ("RB Salzburg", "football_team_rb_salzburg"),
        ("Sparta Prague", "football_team_sparta_praha"),
    ],
)
def test_evidenced_espn_spellings_resolve_to_existing_canonical_teams(
    monkeypatch, name, expected
):
    # No stored provider mapping and no exact normalized-name row for league 3:
    # the competition-scoped configured alias is what must resolve it.
    monkeypatch.setattr(storage, "get_team_identity_by_provider", lambda *a, **k: None)
    monkeypatch.setattr(
        storage, "get_team_identities_by_normalized_name", lambda *a, **k: []
    )
    monkeypatch.setattr(
        storage, "get_team_identities_by_canonical_id", lambda *a, **k: []
    )
    resolved = team_identity.resolve_canonical_team_id(
        name, "espn_soccer", "2790", league_id=3
    )
    assert resolved == expected


def test_an_unknown_team_still_fails_closed(monkeypatch):
    monkeypatch.setattr(storage, "get_team_identity_by_provider", lambda *a, **k: None)
    monkeypatch.setattr(
        storage, "get_team_identities_by_normalized_name", lambda *a, **k: []
    )
    monkeypatch.setattr(
        storage, "get_team_identities_by_canonical_id", lambda *a, **k: []
    )
    assert (
        team_identity.resolve_canonical_team_id(
            "Some Unheard Club", "espn_soccer", "99999", league_id=3
        )
        is None
    )


def test_repeated_resolution_does_not_repeat_database_reads(monkeypatch):
    per_team = []
    index_reads = []
    monkeypatch.setattr(
        storage,
        "get_team_identity_by_provider",
        lambda *a, **k: per_team.append(a) or None,
    )
    monkeypatch.setattr(
        storage, "get_team_identities_by_normalized_name", lambda *a, **k: []
    )
    monkeypatch.setattr(
        storage,
        "list_team_identities",
        lambda *a, **k: index_reads.append(a) or [],
    )
    for _ in range(3):
        team_identity.resolve_canonical_team_id(
            "RB Salzburg", "espn_soccer", "2790", league_id=3
        )
    # The table is read once for the scope, then every lookup is in memory:
    # neither the per-team provider read nor the name query is repeated.
    assert len(index_reads) == 1
    assert per_team == []


# ---------------------------------------------------------------------------
# One selector: production and backtest share the gate and ranking
# ---------------------------------------------------------------------------

def _evidence(samples, accuracy, low, confidence):
    return {
        "samples": samples,
        "accuracy": accuracy,
        "accuracy_ci95": [low, 1.0],
        "lift_wilson_low": low - 0.33,
        "confidence": confidence,
    }


def test_evaluate_candidate_set_applies_floor_lift_and_ranking():
    candidates = [
        {
            "market": "match_result",
            "selection": "home_win",
            "line": None,
            "probability": 0.55,
            "evidence": _evidence(60, 0.55, 0.45, "MODERATE"),
        },
        {
            "market": "btts",
            "selection": "yes",
            "line": None,
            "probability": 0.90,
            "evidence": _evidence(5, 0.90, 0.60, "INSUFFICIENT_DATA"),
        },
        {
            "market": "double_chance",
            "selection": "home_or_draw",
            "line": None,
            "probability": 0.759,
            "evidence": _evidence(60, 0.60, 0.50, "MODERATE"),
        },
    ]
    decision = mi.evaluate_candidate_set(candidates, min_samples=30)
    assert decision["status"] == "SELECTED"
    assert decision["best"]["selection"] == "home_or_draw"
    assert decision["rejected"] == {"insufficient_evidence": 1}


def test_backtest_select_uses_the_production_gate(monkeypatch):
    candidates = [
        {
            "market": "match_result",
            "selection": "home_win",
            "line": None,
            "probability": 0.40,
            "evidence": _evidence(60, 0.55, 0.45, "MODERATE"),
        },
        {
            "market": "btts",
            "selection": "yes",
            "line": None,
            "probability": 0.60,
            "evidence": _evidence(60, 0.55, 0.45, "MODERATE"),
        },
    ]
    pool = {
        (item["market"], item["selection"], item["line"]): item["evidence"]
        for item in candidates
    }
    monkeypatch.setattr(mmb, "evidence_from_block", lambda block, min_samples: block)

    production = mi.evaluate_candidate_set(
        [dict(item) for item in candidates],
        min_samples=30,
        probability_floor=mi.MIN_SELECTION_PROBABILITY,
    )
    backtest = mmb.select(
        [dict(item) for item in candidates],
        pool,
        min_samples=30,
        probability_floor=mi.MIN_SELECTION_PROBABILITY,
    )
    assert production["status"] == "SELECTED"
    assert backtest["status"] == "SELECTED"
    assert (
        backtest["selection"]["selection"] == production["best"]["selection"]
    )
    assert backtest["rejected"] == production["rejected"]
