"""Part 3 live-monitoring, terminal routing and conflict-preservation coverage."""

import datetime as dt

import pytest

import lifecycle_storage as lstore
import live_lifecycle
import provider_registry
import storage
import telegram_bot


def _iso(hours: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()


def _seed(**overrides):
    record = {
        "lifecycle_id": "football:espn_soccer:9001",
        "sport": "football",
        "canonical_fixture_key": "espn_soccer:9001",
        "provider": "espn_soccer",
        "provider_fixture_id": "9001",
        "league_id": 39,
        "season": 2026,
        "home_team_id": "arsenal",
        "away_team_id": "chelsea",
        "kickoff_at": _iso(-1),
        "stage": "TRACKED",
        "provider_status": "NS",
    }
    record.update(overrides)
    return lstore.upsert_lifecycle(record)


def _live_payload(status="1H", elapsed=30, home=1, away=0):
    return {
        "fixture": {
            "id": 9001,
            "date": _iso(-1),
            "status": {"short": status, "elapsed": elapsed, "long": "In Progress"},
        },
        "league": {"id": 39, "season": 2026, "name": "Premier League"},
        "teams": {"home": {"id": 42, "name": "Arsenal"}, "away": {"id": 49, "name": "Chelsea"}},
        "goals": {"home": home, "away": away},
        "provider_provenance": {
            "provider": "espn_soccer",
            "provider_fixture_id": "9001",
        },
        "retrieved_at": _iso(0),
    }


def _finished_payload(home=2, away=1, status="FT"):
    payload = _live_payload(status=status, elapsed=None, home=home, away=away)
    payload["fixture"]["status"] = {"short": status, "long": status}
    payload["score"] = {
        "halftime": {"home": home, "away": away},
        "fulltime": {"home": home, "away": away},
        "extratime": {"home": None, "away": None},
        "penalty": {"home": None, "away": None},
    }
    return payload


def _nba_live_payload(status="Q2", timer="05:30", period=2, home=55, away=50):
    return {
        "id": 401910001,
        "date": _iso(-1),
        "status": {"short": status, "timer": timer, "period": period, "long": status},
        "league": {"id": 12, "season": 2026, "name": "NBA"},
        "teams": {"home": {"id": 1, "name": "Home"}, "away": {"id": 2, "name": "Away"}},
        "scores": {"home": {"total": home}, "away": {"total": away}},
        "provider_provenance": {"provider": "espn_nba", "provider_fixture_id": "401910001"},
        "retrieved_at": _iso(0),
    }


# ---------------------------------------------------------------------------
# Observation identity and duplicate polling
# ---------------------------------------------------------------------------

def test_observation_state_key_changes_with_every_observed_field():
    base = {"status": "1H", "score": {"home": 0, "away": 0}, "clock": 10, "period": "1H"}
    same = live_lifecycle._observation_state_key("football", dict(base))
    assert live_lifecycle._observation_state_key("football", dict(base)) == same
    for change in (
        {"status": "2H"},
        {"score": {"home": 1, "away": 0}},
        {"clock": 11},
        {"period": "2H"},
    ):
        changed = {**base, **change}
        assert live_lifecycle._observation_state_key("football", changed) != same


def test_duplicate_observation_is_not_recorded_again():
    row = _seed()
    first = lstore.record_observation(
        lifecycle_id=row["lifecycle_id"],
        provider="espn_soccer",
        context="live",
        observation_timestamp=_iso(0),
        observation_key="dup-key",
    )
    second = lstore.record_observation(
        lifecycle_id=row["lifecycle_id"],
        provider="espn_soccer",
        context="live",
        observation_timestamp=_iso(0),
        observation_key="dup-key",
    )
    assert first["recorded"] is True
    assert second["recorded"] is False
    assert len(lstore.get_observations(row["lifecycle_id"])) == 1


def test_repeated_monitor_polls_of_an_unchanged_fixture_record_one_observation(monkeypatch):
    row = _seed(stage="PREMATCH_SNAPSHOT_SAVED", provider_status="NS")
    payload = _live_payload()
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: payload)
    monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda *a, **k: None)

    first = live_lifecycle.monitor()
    second = live_lifecycle.monitor()

    assert first["live_observations"] == 1
    assert second["live_observations"] == 0
    observations = [
        o
        for o in lstore.get_observations(row["lifecycle_id"])
        if o["lifecycle_context"] == "live"
    ]
    assert len(observations) == 1


def test_unchanged_poll_still_refreshes_last_processed_at(monkeypatch):
    """A quiet poll must prove monitoring is alive.

    ``last_processed_at`` is the only record of when a tracked fixture was last
    polled. Refreshing it only on a stage change left a continuously polled
    fixture looking abandoned: production showed 2026-12-05T00:14:57 while the
    same row was polled at 02:36.
    """
    stale = "2026-01-01T00:00:00+00:00"
    row = _seed(
        stage="INPLAY_OBSERVATION_RECORDED",
        provider_status="1H",
        last_processed_at=stale,
    )
    payload = _live_payload()
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: payload)
    monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda *a, **k: None)

    live_lifecycle.monitor()

    stored = lstore.get_lifecycle(row["lifecycle_id"])
    assert stored["stage"] == "INPLAY_OBSERVATION_RECORDED"
    assert stored["last_processed_at"] != stale
    assert stored["last_processed_at"] > stale


# ---------------------------------------------------------------------------
# Terminal and interrupted statuses
# ---------------------------------------------------------------------------

def test_terminal_status_is_routed_before_the_post_kickoff_timeout(monkeypatch):
    row = _seed(stage="LIVE", provider_status="1H")
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _finished_payload())

    result = live_lifecycle.monitor()

    assert result["finished_detected"] == 1
    stored = lstore.get_lifecycle(row["lifecycle_id"])
    assert stored["stage"] == "FINAL_RESULT_PENDING"
    assert stored["provider_status"] == "FT"


def test_postponed_fixture_is_never_classified_as_completed(monkeypatch):
    row = _seed(stage="LIVE", provider_status="1H")
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _finished_payload(status="PST"))

    result = live_lifecycle.monitor()

    assert result["finished_detected"] == 0
    assert result["interrupted_detected"] == 1
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "LIVE"


# ---------------------------------------------------------------------------
# Capability verification from a genuine in-play payload
# ---------------------------------------------------------------------------

def test_in_play_payload_promotes_a_partially_verified_live_provider(monkeypatch):
    provider_registry.reset_capability_state()
    try:
        assert provider_registry.supports("espn_nba", "live", field="score") is False
        _seed(
            lifecycle_id="basketball:espn_nba:401910001",
            canonical_fixture_key="espn_nba:401910001",
            sport="basketball",
            provider="espn_nba",
            provider_fixture_id="401910001",
            league_id=12,
            season=2026,
            home_team_id="home",
            away_team_id="away",
            stage="PREMATCH_SNAPSHOT_SAVED",
        )
        monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _nba_live_payload())
        monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda *a, **k: None)

        result = live_lifecycle.monitor()

        assert result["live_capabilities_promoted"] == 1
        assert provider_registry.supports("espn_nba", "live", field="score") is True
        assert provider_registry.supports("espn_nba", "live", field="clock") is True
    finally:
        provider_registry.reset_capability_state()


def test_capability_is_not_promoted_from_a_payload_that_is_not_in_play(monkeypatch):
    provider_registry.reset_capability_state()
    try:
        _seed(
            lifecycle_id="basketball:espn_nba:401910001",
            canonical_fixture_key="espn_nba:401910001",
            sport="basketball",
            provider="espn_nba",
            provider_fixture_id="401910001",
            league_id=12,
            season=2026,
            home_team_id="home",
            away_team_id="away",
            stage="PREMATCH_SNAPSHOT_SAVED",
        )
        monkeypatch.setattr(
            live_lifecycle,
            "_fetch_result",
            lambda *a, **k: _nba_live_payload(status="NS", timer=None, period=None),
        )
        monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda *a, **k: None)

        result = live_lifecycle.monitor()

        assert result["live_capabilities_promoted"] == 0
        assert provider_registry.supports("espn_nba", "live", field="score") is False
    finally:
        provider_registry.reset_capability_state()


def test_capability_is_not_promoted_from_a_stale_payload(monkeypatch):
    provider_registry.reset_capability_state()
    try:
        _seed(
            lifecycle_id="basketball:espn_nba:401910001",
            canonical_fixture_key="espn_nba:401910001",
            sport="basketball",
            provider="espn_nba",
            provider_fixture_id="401910001",
            league_id=12,
            season=2026,
            home_team_id="home",
            away_team_id="away",
            stage="PREMATCH_SNAPSHOT_SAVED",
        )
        stale = _nba_live_payload()
        stale["retrieved_at"] = _iso(-1)
        monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: stale)
        monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda *a, **k: None)

        result = live_lifecycle.monitor()

        assert result["live_capabilities_promoted"] == 0
        assert result["live_observations"] == 0
        assert provider_registry.supports("espn_nba", "live", field="score") is False
    finally:
        provider_registry.reset_capability_state()


# ---------------------------------------------------------------------------
# Independent result verification
# ---------------------------------------------------------------------------

def test_result_confirmation_records_the_single_source_honestly():
    confirmation = live_lifecycle._result_confirmation(
        {"sport": "football", "league_id": 39}, "espn_soccer"
    )
    assert confirmation["confirmation"] == "single_source"
    assert confirmation["primary_provider"] == "espn_soccer"
    assert confirmation["independent_providers"] == []


def test_independent_provider_disagreement_leaves_the_result_unresolved(monkeypatch):
    kickoff = "2026-12-01T15:00:00+00:00"
    row = _seed(
        stage="FINAL_RESULT_PENDING",
        kickoff_at=kickoff,
    )
    other = _seed(
        lifecycle_id="football:fotmob:777",
        canonical_fixture_key="fotmob:777",
        provider="fotmob",
        provider_fixture_id="777",
        kickoff_at=kickoff,
        stage="FINAL_RESULT_VERIFIED",
    )
    lstore.record_observation(
        lifecycle_id=other["lifecycle_id"],
        provider="fotmob",
        context="final_result",
        observation_timestamp=_iso(-1),
        provider_status="FT",
        observed_fields={"status": "FT", "goals": {"home": 1, "away": 1}},
        observation_key="fotmob-final-1",
    )
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _finished_payload())
    monkeypatch.setattr(
        live_lifecycle, "_provider_eligible", lambda *a, **k: ("espn_soccer", None)
    )

    result = live_lifecycle.verify_results()

    stored = lstore.get_lifecycle(row["lifecycle_id"])
    assert result["verified"] == 0
    assert stored["stage"] == "FINAL_RESULT_PENDING"
    assert stored["error_state"] == "result_conflict"
    assert lstore.get_latest_final_observation(row["lifecycle_id"]) is None


def test_agreeing_independent_provider_does_not_block_verification(monkeypatch):
    kickoff = "2026-12-02T15:00:00+00:00"
    row = _seed(stage="FINAL_RESULT_PENDING", kickoff_at=kickoff)
    other = _seed(
        lifecycle_id="football:fotmob:778",
        canonical_fixture_key="fotmob:778",
        provider="fotmob",
        provider_fixture_id="778",
        kickoff_at=kickoff,
        stage="FINAL_RESULT_VERIFIED",
    )
    lstore.record_observation(
        lifecycle_id=other["lifecycle_id"],
        provider="fotmob",
        context="final_result",
        observation_timestamp=_iso(-1),
        provider_status="FT",
        observed_fields={"status": "FT", "goals": {"home": 2, "away": 1}},
        observation_key="fotmob-final-2",
    )
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _finished_payload())
    monkeypatch.setattr(
        live_lifecycle, "_provider_eligible", lambda *a, **k: ("espn_soccer", None)
    )

    result = live_lifecycle.verify_results()

    assert result["verified"] == 1
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] in (
        "FINAL_RESULT_VERIFIED",
        "PREDICTION_GRADED",
        "HISTORICAL_RECORD_UPDATED",
    )


# ---------------------------------------------------------------------------
# Telegram live surface and grading tally
# ---------------------------------------------------------------------------

def _live_snapshot(row):
    return storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport=row["sport"],
        league_id=row["league_id"],
        season=row["season"],
        canonical_home_id=row["home_team_id"],
        canonical_away_id=row["away_team_id"],
        home_team="Arsenal",
        away_team="Chelsea",
        kickoff_at=row["kickoff_at"],
        prediction_context="LIVE",
        model_version="football.live.v1",
        feature_version="football.live.features.v1",
        data_cutoff_timestamp=_iso(0),
        markets={"match_result": {"home_win": 0.62, "draw": 0.23, "away_win": 0.15}},
        confidence={"label": "Moderate"},
        prediction_record={"markets": {"match_result": {"home_win": 0.62}}},
        idempotency_key="live-snapshot-1",
        lifecycle_id=row["lifecycle_id"],
    )


def test_telegram_live_reports_persisted_status_score_and_prediction(monkeypatch):
    row = _seed(stage="LIVE", provider_status="1H")
    lstore.record_observation(
        lifecycle_id=row["lifecycle_id"],
        provider="espn_soccer",
        context="live",
        observation_timestamp=_iso(0),
        provider_status="1H",
        observed_fields={
            "status": "1H",
            "score": {"home": 1, "away": 0},
            "clock": 30,
            "period": "1H",
        },
        observation_key="live-obs-1",
    )
    _live_snapshot(row)

    text = telegram_bot.handle_live_op()

    assert "Arsenal vs Chelsea" in text
    assert "1H" in text
    assert "1-0" in text
    assert "LIVE" in text
    assert "football.live.v1" in text


def test_telegram_live_reports_when_nothing_is_in_play():
    text = telegram_bot.handle_live_op()
    assert "No fixture is currently tracked as in play" in text


def test_grading_summary_counts_settled_markets():
    row = _seed(stage="PREDICTION_GRADED")
    for index, status in enumerate(("WON", "WON", "LOST")):
        lstore.save_grading(
            {
                "snapshot_id": 1,
                "lifecycle_id": row["lifecycle_id"],
                "sport": "football",
                "market": f"market_{index}",
                "predicted_output": {"selection": "home_win"},
                "actual_outcome": {"won": status == "WON"},
                "settlement_status": status,
                "settlement_rules_version": "test",
                "result_provenance": {"provider": "espn_soccer"},
                "grading_key": f"grading-{index}",
            }
        )
    assert lstore.grading_summary(row["lifecycle_id"]) == {"WON": 2, "LOST": 1}


def test_a_scheduled_fixture_is_not_an_interruption():
    """Waiting for kick-off must never be recorded as an interrupted match."""
    import live_lifecycle

    scheduled = {"fixture": {"status": {"short": "NS", "long": "Not Started"}}}
    assert live_lifecycle.classify_non_play(scheduled, "football") == "scheduled"

    for status in ("PST", "CANC", "ABD", "AWD", "WO", "SUSP", "INT"):
        payload = {"fixture": {"status": {"short": status, "long": status}}}
        assert live_lifecycle.classify_non_play(payload, "football") == "interrupted", status

    finished = {"fixture": {"status": {"short": "FT", "long": "Full Time"}}}
    assert live_lifecycle.classify_non_play(finished, "football") == "finished"

    live = {"fixture": {"status": {"short": "2H", "long": "Second Half", "elapsed": 60}}}
    assert live_lifecycle.classify_non_play(live, "football") == "scheduled"
