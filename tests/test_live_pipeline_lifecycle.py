"""Integration coverage for the lifecycle-backed discovery, Telegram and result paths."""

import datetime as dt

import pytest

import lifecycle_storage as lstore
import live_lifecycle
import live_providers
import provider_registry
import storage
import telegram_bot
import team_identity
import time_utils


def _iso(hours: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()


def _seed(**overrides):
    record = {
        "lifecycle_id": "football:api_football:9001",
        "sport": "football",
        "canonical_fixture_key": "api_football:9001",
        "provider": "api_football",
        "provider_fixture_id": "9001",
        "league_id": 39,
        "season": 2026,
        "home_team_id": "arsenal",
        "away_team_id": "chelsea",
        "kickoff_at": _iso(3),
        "stage": "TRACKED",
        "provider_status": "NS",
    }
    record.update(overrides)
    return lstore.upsert_lifecycle(record)


def _save_snapshot(row, key_suffix="PRE_MATCH"):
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
        prediction_context="PRE_MATCH",
        data_cutoff_timestamp=row["kickoff_at"],
        markets={"match_result": {"home_win": 0.55, "draw": 0.25, "away_win": 0.20}},
        confidence={"label": "Moderate"},
        quality_gate="PASS",
        reason_codes=[],
        prediction_record={
            "fixture_id": int(row["provider_fixture_id"]),
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "markets": {"match_result": {"home_win": 0.55, "draw": 0.25, "away_win": 0.20}},
            "confidence": {"label": "Moderate"},
        },
        idempotency_key=f"{row['lifecycle_id']}:{key_suffix}:{row['kickoff_at']}",
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 30}},
    )


def _finished_payload():
    return {
        "fixture": {"id": 9001, "date": _iso(-4), "status": {"short": "FT", "long": "Full Time"}},
        "league": {"id": 39, "season": 2026, "name": "Premier League"},
        "teams": {"home": {"id": 42, "name": "Arsenal"}, "away": {"id": 49, "name": "Chelsea"}},
        "goals": {"home": 2, "away": 1},
        "score": {
            "halftime": {"home": 1, "away": 0},
            "fulltime": {"home": 2, "away": 1},
            "extratime": {"home": None, "away": None},
            "penalty": {"home": None, "away": None},
        },
        "provider_provenance": {"provider": "api_football"},
    }


def _canonical_resolver(monkeypatch):
    canon = {"Arsenal": "arsenal", "Chelsea": "chelsea"}

    def fake_resolve(name=None, provider=None, provider_id=None, league_id=None, raw_name=None, **kwargs):
        return canon.get(raw_name or name)

    monkeypatch.setattr(team_identity, "resolve_canonical_team_id", fake_resolve)


def test_finished_without_live_window_verifies_grades_persists_and_recovers(monkeypatch):
    # Keyless ESPN is the only routable live provider after the retirement.
    row = _seed(
        lifecycle_id="football:espn_soccer:9001",
        canonical_fixture_key="espn_soccer:9001",
        provider="espn_soccer",
        provider_fixture_id="9001",
        stage="PREMATCH_SNAPSHOT_SAVED",
        kickoff_at=_iso(-4),
    )
    _save_snapshot(row)
    payload = _finished_payload()
    _canonical_resolver(monkeypatch)
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *args, **kwargs: payload)
    # No live payload ever arrives; the match is already past its 3h window.

    live_lifecycle.monitor()
    row = lstore.get_lifecycle(row["lifecycle_id"])
    assert row["stage"] == "FINAL_RESULT_PENDING"
    assert lstore.get_observations(row["lifecycle_id"]) == []

    real_save = storage.save_verified_live_result
    monkeypatch.setattr(
        storage, "save_verified_live_result", lambda **kwargs: {"saved": False, "reason": "transient_write"}
    )
    first = live_lifecycle.verify_results()
    row = lstore.get_lifecycle(row["lifecycle_id"])
    assert first["verified"] == 1
    assert row["stage"] == "PREDICTION_GRADED"
    assert row["error_class"] == "historical_persistence_failed"
    graded_after_first = _grading_keys()
    assert graded_after_first, "grading must happen before historical persistence"
    assert storage.get_historical_fixtures(39, 2026) == []

    monkeypatch.setattr(storage, "save_verified_live_result", real_save)
    second = live_lifecycle.verify_results()
    row = lstore.get_lifecycle(row["lifecycle_id"])
    assert second["persisted"] == 1
    assert row["stage"] == "HISTORICAL_RECORD_UPDATED"
    assert row["error_state"] is None
    assert _grading_keys() == graded_after_first, "retries must not duplicate grading rows"
    snapshots = storage.get_prediction_snapshots(fixture_id=9001, sport="football")
    assert len(snapshots) == 1, "retries must not duplicate prediction snapshots"
    history = storage.get_historical_fixtures(39, 2026)
    assert len(history) == 1
    assert history[0]["fixture"]["id"] == 9001
    assert history[0]["goals"] == {"home": 2, "away": 1}


def test_prematch_prediction_settles_without_any_live_observation(monkeypatch):
    """A missed polling cycle must not strand a PRE_MATCH prediction.

    The lifecycle monitor is never called here: verify_results() itself must
    settle an old PRE_MATCH snapshot from verified terminal evidence, while a
    fixture still inside its playing window stays untouched.
    """
    recent = _seed(
        lifecycle_id="football:espn_soccer:9101",
        canonical_fixture_key="espn_soccer:9101",
        provider="espn_soccer",
        provider_fixture_id="9101",
        stage="PREMATCH_SNAPSHOT_SAVED",
        kickoff_at=_iso(-1),
    )
    _save_snapshot(recent, key_suffix="PRE_MATCH_RECENT")

    old = _seed(
        lifecycle_id="football:espn_soccer:9001",
        canonical_fixture_key="espn_soccer:9001",
        provider="espn_soccer",
        provider_fixture_id="9001",
        stage="PREMATCH_SNAPSHOT_SAVED",
        kickoff_at=_iso(-4),
    )
    _save_snapshot(old, key_suffix="PRE_MATCH_OLD")

    _canonical_resolver(monkeypatch)
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *args, **kwargs: _finished_payload())
    monkeypatch.setattr(storage, "save_verified_live_result", lambda **kwargs: {"saved": True})

    result = live_lifecycle.verify_results()
    assert result["verified"] == 1
    assert result["graded_rows"] == 1
    assert result["deferred_in_play"] >= 1
    assert lstore.get_lifecycle(old["lifecycle_id"])["stage"] == "HISTORICAL_RECORD_UPDATED"
    assert lstore.get_lifecycle(recent["lifecycle_id"])["stage"] == "PREMATCH_SNAPSHOT_SAVED"
    graded = _grading_keys()
    assert graded, "the PRE_MATCH snapshot must be graded from the verified result"

    # A repeat run cannot duplicate the ledger or re-verify the settled fixture.
    again = live_lifecycle.verify_results()
    assert again["graded_rows"] == 0
    assert _grading_keys() == graded


def _grading_keys():
    rows = lstore.list_gradings_for_lifecycle(row["lifecycle_id"]) if hasattr(
        lstore, "list_gradings_for_lifecycle"
    ) else []
    if rows:
        return [row["grading_key"] for row in rows]
    conn, _ = storage._connect()
    try:
        return [r[0] for r in conn.execute("SELECT grading_key FROM prediction_grading_ledger").fetchall()]
    finally:
        conn.close()


def test_telegram_fixture_listing_reads_persisted_lifecycle(monkeypatch):
    row = _seed(stage="TRACKED")
    _seed(
        lifecycle_id="football:api_football:9002",
        canonical_fixture_key="api_football:9002",
        provider_fixture_id="9002",
        stage="DISCOVERED",
        home_team_id=None,
        away_team_id=None,
    )
    _save_snapshot(row)

    import api_football

    def forbidden(*args, **kwargs):
        raise AssertionError("fixture listing must not call a provider")

    monkeypatch.setattr(api_football, "get_fixtures_by_date", forbidden)

    fixtures = telegram_bot.get_tracked_fixtures_for_date(time_utils.to_local_datetime(row["kickoff_at"]).date().isoformat())
    assert len(fixtures) == 1
    assert fixtures[0]["teams"]["home"]["name"] == "Arsenal"
    assert fixtures[0]["lifecycle"]["stage"] == "TRACKED"

    params = telegram_bot.parse_operation_parameters(
        "fixtures", f"fixtures Premier League {time_utils.to_local_datetime(row['kickoff_at']).date().isoformat()}"
    )
    message = telegram_bot.handle_fixtures_op(params)
    assert "Arsenal vs Chelsea" in message


def test_empty_listing_reports_diagnostics_without_a_retired_credential(monkeypatch):
    monkeypatch.delenv("API_FOOTBALL_KEY", raising=False)
    monkeypatch.delenv("API_BASKETBALL_KEY", raising=False)
    message = telegram_bot.handle_fixtures_op(
        {"sport": "football", "date": _iso(0)[:10], "date_label": "today", "quantity": 10}
    )
    assert "Lifecycle diagnostics" in message
    assert "Persisted football fixtures" in message
    # The active channels are keyless, so a retired provider's secret must never
    # be named as the reason a listing is empty.
    assert "API_FOOTBALL_KEY" not in message
    assert "API_BASKETBALL_KEY" not in message


def test_telegram_prediction_uses_lifecycle_snapshot(monkeypatch):
    row = _seed(stage="PREMATCH_SNAPSHOT_SAVED")
    _save_snapshot(row)
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda *a, **k: {"discovered": 1, "tracked": 1, "unresolved": 0, "identity_failures": 0, "errors": []},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda *a, **k: {"considered": 1, "processed": 1, "snapshots_saved": 1},
    )

    params = telegram_bot.parse_operation_parameters(
        "predict", f"predict Premier League {time_utils.to_local_datetime(row['kickoff_at']).date().isoformat()}"
    )
    message = telegram_bot.handle_predict_op(params)
    # The default reply is the evidence-based best market only, never the full contract.
    assert "Fixture: Arsenal vs Chelsea" in message
    assert "Best Market:" in message
    assert "Quality Gate" not in message
    # A snapshot written before the selector existed carries no selector
    # decision at all. Rendering that as "NO STRONG MARKET" claimed an
    # abstention the picker never made (the Heerenveen incident), so the reply
    # now reports the missing metadata instead.
    assert "SELECTION NOT RECORDED" in message
    assert "no market passed the selection threshold" not in message
    assert "Quality Gate" not in message
    assert "PREDICTION" not in message


def test_prediction_failure_reports_lifecycle_diagnostics(monkeypatch):
    _seed(
        lifecycle_id="football:api_football:9003",
        canonical_fixture_key="api_football:9003",
        provider_fixture_id="9003",
        stage="TRACKED",
        # Diagnostics scope by the fixture's UTC calendar date; a fixed +4h
        # offset crosses midnight late in the day and made this test flaky.
        kickoff_at=_iso(0),
    )
    lstore.update_lifecycle(
        "football:api_football:9003",
        error_state="season_team_stats unavailable key=secret_12345",
        error_class="model_error",
    )
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda *a, **k: {"discovered": 1, "tracked": 1, "unresolved": 0, "identity_failures": 0, "errors": []},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda *a, **k: {"considered": 1, "processed": 1, "snapshots_saved": 0},
    )

    params = telegram_bot.parse_operation_parameters("predict", "predict Premier League today")
    message = telegram_bot.handle_predict_op(params)

    assert "No football predictions could be produced" in message
    assert "Diagnostic Breakdown" in message
    assert "Fixtures Discovered: 1" in message
    assert "Snapshots Saved: 0" in message
    assert "season_team_stats unavailable" in message
    assert "secret_12345" not in message
    assert "REDACTED" in message


def test_registry_only_advertises_wired_capabilities():
    assert provider_registry.supports("espn_soccer", "discovery", "fixtures", 39)
    assert provider_registry.supports("espn_soccer", "prematch", "statistics", 39)
    assert provider_registry.supports("espn_soccer", "final_result", "score", 39)
    assert provider_registry.supports("espn_soccer", "live", "score", 39)

    # FotMob's public endpoints answer HTTP 401 (verified 2026-12-02), so no
    # FotMob capability is advertised as verified or routable.
    for context in ("discovery", "prematch", "live", "final_result"):
        assert not provider_registry.supports("fotmob", context, "fixtures", 39)
        assert not provider_registry.supports("fotmob", context, "score", 39)
        assert (
            provider_registry.get_provider("fotmob")["capabilities"][context]
            == provider_registry.UNAVAILABLE
        )

    # ESPN NBA is wired for discovery, pre-match data and final results. Its
    # live context is only PARTIALLY_VERIFIED (no in-play game was observed),
    # so no live field is routable.
    assert provider_registry.supports("espn_nba", "discovery", "fixtures", 12)
    assert provider_registry.supports("espn_nba", "prematch", "statistics", 12)
    assert provider_registry.supports("espn_nba", "final_result", "score", 12)
    assert not provider_registry.supports("espn_nba", "live", "score", 12)
    assert not provider_registry.supports("football_data_csv", "final_result", "score", 39)


def test_live_routes_expose_only_verified_scoreboard_fields():
    """A verified live scoreboard must not drag unimplemented feeds with it."""
    # ESPN Soccer live is a scoreboard observation: status, score and clock.
    assert provider_registry.supports("espn_soccer", "live", "score", 39)
    assert provider_registry.supports("espn_soccer", "live", "status", 39)
    assert provider_registry.supports("espn_soccer", "live", "clock", 39)
    for field in ("statistics", "events", "fixtures"):
        assert not provider_registry.supports("espn_soccer", "live", field, 39)
    # `statistics` is *declared* for the live context (the summary endpoint can
    # supply it) but is not routable until its own capability is verified, so it
    # never appears among the currently routable live fields.
    assert provider_registry.context_fields("espn_soccer", "live") == [
        "clock", "score", "statistics", "status",
    ]
    assert [
        field
        for field in provider_registry.context_fields("espn_soccer", "live")
        if provider_registry.supports("espn_soccer", "live", field, 39)
    ] == ["clock", "score", "status"]
    assert "espn_soccer" not in [
        e["provider"]
        for e in provider_registry.route_field("football", "statistics", "live", 39)
    ]
    assert "espn_soccer" not in [
        e["provider"]
        for e in provider_registry.route_field("football", "events", "live", 39)
    ]

    # Detailed live statistics and an event timeline are not implemented in the
    # live route, so they are never advertised as verified acquisition.
    detail = provider_registry.get_provider("espn_soccer")["capability_detail"]
    assert detail["live_scoreboard_score"] == provider_registry.VERIFIED
    assert detail["live_clock_and_period"] == provider_registry.VERIFIED
    assert detail["live_detailed_statistics"] == provider_registry.UNVERIFIED
    assert detail["live_event_timeline"] == provider_registry.UNVERIFIED

    # ESPN NBA live is quarter/clock/score from the scoreboard only, and the
    # whole live context is PARTIALLY_VERIFIED, so none of it is routable yet.
    assert provider_registry.context_fields("espn_nba", "live") == [
        "clock", "score", "status",
    ]
    assert (
        provider_registry.get_provider("espn_nba")["capabilities"]["live"]
        == provider_registry.PARTIALLY_VERIFIED
    )
    for field in ("clock", "score", "status", "statistics", "events", "fixtures"):
        assert not provider_registry.supports("espn_nba", "live", field, 12)
    for field in ("score", "status", "clock", "statistics", "events"):
        assert provider_registry.route_field("basketball", field, "live", 12) == []
    nba_detail = provider_registry.get_provider("espn_nba")["capability_detail"]
    assert nba_detail["live_detailed_statistics"] == provider_registry.UNVERIFIED
    assert nba_detail["live_event_timeline"] == provider_registry.UNVERIFIED

    # Pre-match statistics and final-result score routes are unaffected.
    assert provider_registry.supports("espn_nba", "prematch", "statistics", 12)
    assert provider_registry.supports("espn_soccer", "final_result", "score", 39)
    assert provider_registry.supports("espn_soccer", "prematch", "statistics", 39)


def test_broad_live_declaration_cannot_bypass_granular_detail():
    """A context flag alone must never route a partially verified field."""
    provider_registry.reset_capability_state()
    entry = provider_registry.get_provider("espn_nba")
    details = entry["capability_detail"]
    try:
        # Even if something re-declared the broad live context as verified, the
        # granular capability state still governs the route.
        entry["capabilities"]["live"] = provider_registry.VERIFIED
        assert details["live_scoreboard_score"] == provider_registry.PARTIALLY_VERIFIED
        assert not provider_registry.supports("espn_nba", "live", "score", 12)
        assert provider_registry.route_field("basketball", "score", "live", 12) == []

        # Only a recorded independently verified in-play observation reopens it,
        # and the promotion is scoped to the fields the live context routes.
        provider_registry.record_capability_verification(
            "espn_nba",
            "live",
            ok=True,
            verified_fields=["score", "status", "clock"],
            evidence={
                "provider": "espn_nba",
                "context": "live",
                "ref": "test: in-play scoreboard observed",
            },
        )
        assert provider_registry.supports("espn_nba", "live", "score", 12)
        assert details["live_scoreboard_score"] == provider_registry.VERIFIED
        assert details["live_period_and_clock"] == provider_registry.VERIFIED
        assert details["live_detailed_statistics"] == provider_registry.UNVERIFIED
        assert not provider_registry.supports("espn_nba", "live", "statistics", 12)
    finally:
        provider_registry.reset_capability_state()
    assert not provider_registry.supports("espn_nba", "live", "score", 12)


def test_final_result_never_borrows_another_providers_identity(monkeypatch):
    _seed(
        lifecycle_id="football:football_data_csv:9004",
        canonical_fixture_key="football_data_csv:9004",
        provider="football_data_csv",
        provider_fixture_id="9004",
        stage="FINAL_RESULT_PENDING",
        kickoff_at=_iso(-5),
    )

    import api_football

    def forbidden(*args, **kwargs):
        raise AssertionError("historical-only provider must not supply a live result")

    monkeypatch.setattr(api_football, "get_fixture_result", forbidden)
    live_lifecycle.verify_results()

    row = lstore.get_lifecycle("football:football_data_csv:9004")
    assert row["stage"] == "FINAL_RESULT_PENDING"
    assert row["error_class"] == "provider_not_eligible"


def test_provider_native_ids_are_namespaced(monkeypatch):
    _canonical_resolver(monkeypatch)
    base = {
        "sport": "football",
        "league_id": 39,
        "season": 2026,
        "kickoff_at": _iso(6),
        "home_provider_id": 42,
        "away_provider_id": 49,
        "home_name": "Arsenal",
        "away_name": "Chelsea",
        "status": "NS",
    }
    first = live_lifecycle._persist_identity(
        {**base, "provider": "api_football", "provider_fixture_id": "777"}
    )
    second = live_lifecycle._persist_identity({**base, "provider": "fotmob", "provider_fixture_id": "777"})
    assert first["lifecycle_id"] != second["lifecycle_id"]
    assert first["canonical_fixture_key"] == "api_football:777"
    assert second["canonical_fixture_key"] == "fotmob:777"


@pytest.fixture
def restored_fotmob_discovery():
    """Simulate an independently verified FotMob response for this test only."""
    provider_registry.record_capability_verification(
        "fotmob",
        "discovery",
        ok=True,
        verified_fields=["fixtures"],
        evidence="pytest: simulated verified response",
    )
    try:
        yield
    finally:
        provider_registry.reset_capability_state()


def test_discovery_queries_every_eligible_provider_and_merges(
    monkeypatch, restored_fotmob_discovery
):
    fallback = {
        "fixture": {"id": 6112357, "date": _iso(5), "status": {"short": "NS"}},
        "league": {"id": 39, "season": 2026, "name": "Premier League"},
        "teams": {"home": {"id": 11, "name": "Arsenal"}, "away": {"id": 12, "name": "Chelsea"}},
        "goals": {"home": None, "away": None},
        "provider_provenance": {"provider": "fotmob", "provider_fixture_id": "6112357"},
    }
    monkeypatch.setattr(live_providers, "fotmob_fixtures", lambda date_str: [fallback])
    espn = {
        "fixture": {"id": 401879999, "date": fallback["fixture"]["date"], "status": {"short": "NS"}},
        "league": fallback["league"],
        "teams": {"home": {"id": 357, "name": "Arsenal"}, "away": {"id": 388, "name": "Chelsea"}},
        "goals": {"home": 0, "away": 0},
        "provider_provenance": {"provider": "espn_soccer", "provider_fixture_id": "401879999"},
    }
    monkeypatch.setattr(live_providers, "espn_soccer_fixtures", lambda date_str: [espn])
    _canonical_resolver(monkeypatch)

    from data_resolver import DataResolver

    monkeypatch.setattr(DataResolver, "get_fixtures_for_date", lambda self, date_str, league_id=None: ([], {}))
    result = live_lifecycle.discover("football", horizon_days=0)
    # Both keyless providers were queried and their observations merged into a
    # single canonical fixture; neither provider was skipped.
    attempted = {a["provider"] for a in result["provider_attempts"]}
    assert {"espn_soccer", "fotmob"} <= attempted
    assert result["provider_counts"] == {"fotmob": 1, "espn_soccer": 1}
    assert result["merged_fixtures"] == 1
    rows = lstore.list_lifecycles(sport="football")
    assert len(rows) == 1
    assert rows[0]["provider"] in ("fotmob", "espn_soccer")
    assert rows[0]["canonical_fixture_key"] in ("fotmob:6112357", "espn_soccer:401879999")


def test_prematch_selection_scopes_sport_date_and_excludes_expired(monkeypatch):
    """Stale global records must not consume a scoped, eligible batch."""
    day = _iso(30)[:10]
    for index in range(250):
        _seed(
            lifecycle_id=f"football:api_football:stale{index}",
            canonical_fixture_key=f"api_football:stale{index}",
            provider_fixture_id=str(7000 + index),
            stage="TRACKED",
            kickoff_at=_iso(-24 - index),
        )
    _seed(
        lifecycle_id="football:api_football:unresolved",
        canonical_fixture_key="api_football:unresolved",
        provider_fixture_id="7100",
        stage="DISCOVERED",
        home_team_id=None,
        away_team_id=None,
        kickoff_at=f"{day}T18:00:00+00:00",
    )
    target = _seed(
        lifecycle_id="football:api_football:target",
        canonical_fixture_key="api_football:target",
        provider_fixture_id="7200",
        stage="TRACKED",
        kickoff_at=f"{day}T20:00:00+00:00",
    )
    basketball = _seed(
        lifecycle_id="basketball:espn_nba:target",
        canonical_fixture_key="espn_nba:5200",
        sport="basketball",
        provider="espn_nba",
        provider_fixture_id="5200",
        league_id=12,
        stage="TRACKED",
        kickoff_at=f"{day}T22:00:00+00:00",
    )
    selected = []

    def fake_prematch(row):
        selected.append(row["lifecycle_id"])
        return {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"}

    monkeypatch.setattr(live_lifecycle, "_prematch_football", fake_prematch)
    monkeypatch.setattr(live_lifecycle, "_prematch_basketball", fake_prematch)

    result = live_lifecycle.prematch(limit=1, sport="football", date_str=day)
    assert selected == ["football:api_football:target"]
    assert target["lifecycle_id"] in selected
    assert basketball["lifecycle_id"] not in selected
    assert result["snapshots_saved"] == 1
    assert result["expired"] >= 250
    assert result["unresolved_skipped"] == 1
    stale = lstore.get_lifecycle("football:api_football:stale0")
    assert stale["error_class"] == "kickoff_passed"
    assert stale["stage"] == "TRACKED", "expiry must preserve lifecycle history"


def test_prematch_basketball_scope_does_not_touch_football(monkeypatch):
    day = _iso(30)[:10]
    _seed(
        lifecycle_id="football:api_football:other",
        canonical_fixture_key="api_football:other",
        provider_fixture_id="7300",
        kickoff_at=f"{day}T18:00:00+00:00",
    )
    _seed(
        lifecycle_id="basketball:espn_nba:chosen",
        canonical_fixture_key="espn_nba:5300",
        sport="basketball",
        provider="espn_nba",
        provider_fixture_id="5300",
        league_id=12,
        kickoff_at=f"{day}T22:00:00+00:00",
    )
    selected = []
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_basketball",
        lambda row: selected.append(row["lifecycle_id"]) or {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )

    result = live_lifecycle.prematch(limit=5, sport="basketball", date_str=day, league_id=12)
    assert selected == ["basketball:espn_nba:chosen"]
    assert result["sport"] == "basketball"
    assert result["date"] == day


def test_prematch_exhausted_retry_stops_consuming_batch(monkeypatch):
    day = _iso(30)[:10]
    _seed(
        lifecycle_id="football:api_football:exhausted",
        canonical_fixture_key="api_football:exhausted",
        provider_fixture_id="7400",
        kickoff_at=f"{day}T18:00:00+00:00",
    )
    lstore.update_lifecycle(
        "football:api_football:exhausted",
        retry_count=live_lifecycle.MAX_PREMATCH_RETRIES,
        error_class="model_error",
    )
    called = []
    monkeypatch.setattr(
        live_lifecycle, "_prematch_football", lambda row: called.append(row["lifecycle_id"])
    )
    result = live_lifecycle.prematch(limit=5, sport="football", date_str=day)
    assert called == []
    assert result["retry_exhausted"] == 1


def test_football_snapshot_stores_exact_model_inputs(monkeypatch):
    row = _seed(stage="TRACKED")
    engineered = {
        "home_attack": 1.72,
        "away_defence": 1.11,
        "elo_diff": 31.5,
        "h2h_home_win_rate": 0.5,
    }
    raw_feature_snapshot = {
        "season_home": {"matches": 12},
        "season_away": {"matches": 12},
        "recent_home": {"matches": 5},
        "h2h": {"matches": 6},
    }
    provider_provenance = {"provider": "espn_soccer", "as_of": row["kickoff_at"]}
    prediction = {
        "fixture_id": 9001,
        "home_team": "Arsenal",
        "away_team": "Chelsea",
        "markets": {"match_result": {"home_win": 0.51, "draw": 0.26, "away_win": 0.23}},
        "feature_snapshot": raw_feature_snapshot,
        "provenance": {"provider_statistics": provider_provenance},
        "prediction_record": {
            "model_inputs": {
                "features": dict(engineered),
                "elo_probabilities": {"home_win": 0.48, "draw": 0.27, "away_win": 0.25},
                "elo_weight": 0.2,
                "prediction_timestamp": "2026-11-27T10:00:00+00:00",
                "data_cutoff_timestamp": "2026-11-27T10:00:00+00:00",
                "model_version": "v3.0.0",
                "feature_version": "v3.0.0",
            }
        },
    }
    monkeypatch.setattr(live_lifecycle, "_provider_eligible", lambda *a, **k: ("espn_soccer", None))
    monkeypatch.setattr(
        live_lifecycle,
        "_fetch_result",
        lambda *a, **k: {
            "fixture": {"id": 9001, "date": row["kickoff_at"], "status": {"short": "NS"}},
            "league": {"id": 39, "season": 2026},
            "teams": {"home": {"id": 1, "name": "Arsenal"}, "away": {"id": 2, "name": "Chelsea"}},
        },
    )
    import main as app_main

    monkeypatch.setattr(app_main, "predict_fixture", lambda *a, **k: prediction)
    captured = {}

    def fake_save(**kwargs):
        captured.update(kwargs)
        return 1

    import storage as storage_module

    monkeypatch.setattr(storage_module, "save_prediction_snapshot", fake_save)

    result = live_lifecycle._prematch_football(row)
    assert result["stage"] == "PREMATCH_SNAPSHOT_SAVED"
    assert captured["features"] == engineered
    assert captured["model_inputs"]["features"] == engineered
    assert captured["model_inputs"]["elo_weight"] == 0.2
    assert captured["model_inputs"]["feature_snapshot"] == raw_feature_snapshot
    assert captured["model_inputs"]["feature_provenance"]["provider_statistics"] == provider_provenance
    assert captured["model_inputs"]["provider"] == "api_football"
    assert captured["prediction_context"] == "PRE_MATCH"


def test_football_snapshot_refuses_missing_model_inputs(monkeypatch):
    row = _seed(stage="TRACKED")
    monkeypatch.setattr(live_lifecycle, "_provider_eligible", lambda *a, **k: ("espn_soccer", None))
    monkeypatch.setattr(
        live_lifecycle,
        "_fetch_result",
        lambda *a, **k: {
            "fixture": {"id": 9001, "date": row["kickoff_at"], "status": {"short": "NS"}},
            "league": {"id": 39, "season": 2026},
            "teams": {"home": {"id": 1, "name": "Arsenal"}, "away": {"id": 2, "name": "Chelsea"}},
        },
    )
    import main as app_main

    monkeypatch.setattr(
        app_main,
        "predict_fixture",
        lambda *a, **k: {"fixture_id": 9001, "prediction_record": {}, "feature_snapshot": {}},
    )
    saved = []
    import storage as storage_module

    monkeypatch.setattr(storage_module, "save_prediction_snapshot", lambda **k: saved.append(k) or 1)

    result = live_lifecycle._prematch_football(row)
    assert result["error_class"] == "model_input_fidelity_error"
    assert saved == []
    updated = lstore.get_lifecycle(row["lifecycle_id"])
    assert updated["stage"] == "TRACKED"


def test_telegram_prematch_is_scoped_to_request(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        live_lifecycle,
        "discover",
        lambda *a, **k: {"discovered": 0, "tracked": 0, "unresolved": 0, "identity_failures": 0, "errors": []},
    )

    def fake_prematch(**kwargs):
        captured.update(kwargs)
        return {"eligible": 0, "processed": 0, "snapshots_saved": 0}

    monkeypatch.setattr(live_lifecycle, "prematch", fake_prematch)
    monkeypatch.setattr(live_lifecycle, "diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: [])

    telegram_bot._lifecycle_predictions("basketball", "2026-11-28", 1, 12)
    assert captured == {
        "limit": None,
        "sport": "basketball",
        "date_str": "2026-11-28",
        "league_id": 12,
    }


def test_autonomous_prematch_is_not_limited_to_one_sport(monkeypatch):
    day = _iso(30)[:10]
    _seed(
        lifecycle_id="football:api_football:auto",
        canonical_fixture_key="api_football:auto",
        provider_fixture_id="7500",
        kickoff_at=f"{day}T18:00:00+00:00",
    )
    _seed(
        lifecycle_id="basketball:espn_nba:auto",
        canonical_fixture_key="espn_nba:5500",
        sport="basketball",
        provider="espn_nba",
        provider_fixture_id="5500",
        league_id=12,
        kickoff_at=f"{day}T20:00:00+00:00",
    )
    selected = []
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_football",
        lambda row: selected.append(row["sport"]) or {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_basketball",
        lambda row: selected.append(row["sport"]) or {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )
    result = live_lifecycle.prematch(limit=5)
    assert set(selected) == {"football", "basketball"}
    assert result["sport"] is None


def test_fail_exhausts_bounded_prematch_retries():
    row = _seed(
        lifecycle_id="football:api_football:cap",
        canonical_fixture_key="api_football:cap",
        provider_fixture_id="7600",
    )
    row = lstore.update_lifecycle(row["lifecycle_id"], retry_count=live_lifecycle.MAX_PREMATCH_RETRIES)
    result = live_lifecycle._fail(
        row, RuntimeError("persistent"), "model_error", max_retries=live_lifecycle.MAX_PREMATCH_RETRIES
    )
    assert result["error_class"] == "model_error_exhausted"
    assert result["next_retry_at"] is None


def test_prematch_pages_through_more_than_one_queue_page(monkeypatch):
    """Ineligible rows inside the window must not cap the eligible batch.

    The pre-fix selector read at most one 1000-row page of candidates, so a
    backlog of identity-unresolved rows sorted ahead of the valid fixtures
    silently hid them. Selection now pages until the batch is full or the
    window is exhausted.
    """
    day = _iso(30 * 24)[:10]
    for index in range(1100):
        _seed(
            lifecycle_id=f"football:api_football:noident{index}",
            canonical_fixture_key=f"api_football:noident{index}",
            provider_fixture_id=str(8000 + index),
            home_team_id=None,
            away_team_id=None,
            kickoff_at=f"{day}T06:00:00+00:00",
        )
    targets = []
    for index, hour in enumerate((18, 20)):
        targets.append(
            _seed(
                lifecycle_id=f"football:api_football:valid{index}",
                canonical_fixture_key=f"api_football:valid{index}",
                provider_fixture_id=str(9000 + index),
                kickoff_at=f"{day}T{hour:02d}:00:00+00:00",
            )["lifecycle_id"]
        )
    selected = []
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_football",
        lambda row: selected.append(row["lifecycle_id"]) or {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )

    result = live_lifecycle.prematch(limit=5, sport="football", date_str=day)
    assert selected == targets
    assert result["eligible"] == 2
    assert result["snapshots_saved"] == 2
    assert result["scanned_pages"] > 5
    assert result["considered"] >= 1100


def test_kickoff_date_filters_use_prediction_timezone_calendar_date(monkeypatch):
    """Kickoff filters select the *local* calendar date of the instant."""
    day = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=30)
    prev = day - dt.timedelta(days=1)
    nxt = day + dt.timedelta(days=1)

    def seed(name, kickoff):
        return _seed(
            lifecycle_id=f"football:api_football:{name}",
            canonical_fixture_key=f"api_football:{name}",
            provider_fixture_id=name,
            kickoff_at=kickoff,
        )["lifecycle_id"]

    before_midnight = seed("before", f"{prev}T23:59:59+00:00")
    midnight = seed("midnight", f"{day}T00:00:00+00:00")
    late = seed("late", f"{day}T23:59:59+00:00")
    # Local calendar date is ``day`` but the instant belongs to the previous
    # UTC day: 01:00+03:00 == 22:00Z the day before.
    local_ahead = seed("ahead", f"{day}T01:00:00+03:00")
    # Local calendar date is ``day`` but the instant belongs to the next UTC
    # day: 23:00-03:00 == 02:00Z the day after.
    local_behind = seed("behind", f"{day}T23:00:00-03:00")

    stored = lstore.get_lifecycle(local_ahead)
    assert stored["kickoff_at"] == f"{prev}T22:00:00+00:00", "kickoff must be stored in UTC"
    assert lstore.get_lifecycle(local_behind)["kickoff_at"] == f"{nxt}T02:00:00+00:00"
    # Selection follows the local calendar date in config.PREDICTION_TIMEZONE
    # (Africa/Lagos = UTC+1), not the UTC date of the instant.
    assert [r["lifecycle_id"] for r in lstore.list_lifecycles(kickoff_on=prev.isoformat())] == [
        local_ahead,
    ]
    assert [r["lifecycle_id"] for r in lstore.list_lifecycles(kickoff_on=day.isoformat())] == [
        before_midnight,
        midnight,
    ]
    assert [r["lifecycle_id"] for r in lstore.list_lifecycles(kickoff_on=nxt.isoformat())] == [
        late,
        local_behind,
    ]

    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_football",
        lambda row: {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )
    for date, expected in (
        (day.isoformat(), [before_midnight, midnight]),
        (prev.isoformat(), [local_ahead]),
        (nxt.isoformat(), [late, local_behind]),
    ):
        selected = []
        monkeypatch.setattr(
            live_lifecycle,
            "_prematch_football",
            lambda row: selected.append(row["lifecycle_id"]) or {**row, "stage": "PREMATCH_SNAPSHOT_SAVED"},
        )
        live_lifecycle.prematch(limit=10, sport="football", date_str=date)
        assert selected == expected, f"local date scoping failed for {date}"


def test_past_kickoff_with_foreign_offset_is_expired_not_selected(monkeypatch):
    """A passed kickoff stops consuming capacity regardless of stored offset."""
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    local = past.astimezone(dt.timezone(dt.timedelta(hours=-11))).isoformat()
    row = _seed(
        lifecycle_id="football:api_football:passed",
        canonical_fixture_key="api_football:passed",
        provider_fixture_id="9100",
        kickoff_at=local,
    )
    assert row["kickoff_at"] == past.isoformat()
    selected = []
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_football",
        lambda item: selected.append(item["lifecycle_id"]) or item,
    )
    # The expiry sweep is bounded by the requested local calendar date, which
    # is the date the fixture is actually played on in the configured zone.
    local_day = time_utils.local_calendar_date(row["kickoff_at"]).isoformat()
    result = live_lifecycle.prematch(limit=5, sport="football", date_str=local_day)
    assert selected == []
    assert result["expired"] == 1
    stored = lstore.get_lifecycle("football:api_football:passed")
    assert stored["error_class"] == "kickoff_passed"
    assert stored["stage"] == "TRACKED"


def test_telegram_scope_passes_local_date_to_prematch(monkeypatch):
    """The requested Telegram date is the local calendar date end to end."""
    day = (dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=3)).isoformat()
    assert telegram_bot.resolve_date(day)[0] == day
    captured = {}
    monkeypatch.setattr(live_lifecycle, "discover", lambda *a, **k: {"discovered": 0})
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **kwargs: captured.update(kwargs) or {"eligible": 0, "processed": 0, "snapshots_saved": 0},
    )
    monkeypatch.setattr(live_lifecycle, "diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: [])

    telegram_bot._lifecycle_predictions("football", day, 1, None)
    assert captured["date_str"] == day
    assert captured["sport"] == "football"
    assert captured["league_id"] is None


def _espn_soccer_live_event():
    """A scoreboard event shaped exactly like ESPN's in-play soccer payload."""
    return {
        "id": "401931997",
        "date": "2026-11-29T01:00Z",
        "status": {
            "displayClock": "89'",
            "period": 2,
            "type": {
                "name": "STATUS_SECOND_HALF",
                "state": "in",
                "completed": False,
                "description": "Second Half",
                "detail": "89'",
            },
        },
        "season": {"year": 2026},
        "competitions": [
            {
                "competitors": [
                    {"homeAway": "home", "score": "2", "team": {"id": "1", "displayName": "Home FC"}},
                    {"homeAway": "away", "score": "1", "team": {"id": "2", "displayName": "Away FC"}},
                ]
            }
        ],
    }


def _espn_nba_live_event():
    return {
        "id": "401910050",
        "date": "2026-11-29T01:30Z",
        "season": {"year": 2027, "type": 2},
        "competitions": [
            {
                "status": {
                    "displayClock": "6:17",
                    "period": 3,
                    "type": {"name": "STATUS_IN_PROGRESS", "state": "in", "detail": "6:17 - 3rd Quarter"},
                },
                "competitors": [
                    {
                        "homeAway": "home",
                        "score": "73",
                        "team": {"id": "5", "displayName": "Home Five"},
                    },
                    {
                        "homeAway": "away",
                        "score": "60",
                        "team": {"id": "6", "displayName": "Away Six"},
                    },
                ],
            }
        ],
    }


def test_espn_soccer_in_play_payload_maps_to_canonical_live_state(monkeypatch):
    """In-play ESPN soccer carries a period and minute; it must not be called NS."""
    import historical_match_policy
    import main as app_main

    parsed = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    assert parsed["fixture"]["status"]["short"] == "2H"
    assert parsed["fixture"]["status"]["elapsed"] == 89
    assert parsed["goals"] == {"home": 2, "away": 1}
    assert parsed["retrieved_at"]
    assert historical_match_policy.is_live_match(parsed, sport="football")
    # A provider that only reports a generic in-play state must still count as
    # live, never as pre-match.
    assert "LIVE" in app_main.FOOTBALL_LIVE_STATUSES
    assert historical_match_policy.is_live_match(
        {"fixture": {"status": {"short": "LIVE"}}}, sport="football"
    )


def test_espn_nba_live_payload_exposes_quarter_clock_and_score():
    import historical_match_policy

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    assert game["status"]["short"] == "Q3"
    assert game["status"]["period"] == 3
    assert game["status"]["timer"] == "6:17"
    assert game["scores"] == {"home": {"total": 73}, "away": {"total": 60}}
    assert game["retrieved_at"]
    assert historical_match_policy.is_live_match(game, sport="basketball")


def test_monitor_polls_espn_fixture_when_provider_has_no_bulk_live_endpoint(monkeypatch):
    """A tracked ESPN fixture must be polled per id; only in-play payloads count."""
    row = _seed(
        lifecycle_id="football:espn_soccer:401931997",
        canonical_fixture_key="espn_soccer:401931997",
        provider="espn_soccer",
        provider_fixture_id="401931997",
        stage="PREMATCH_SNAPSHOT_SAVED",
        kickoff_at=_iso(-1),
    )
    _save_snapshot(row)
    live_payload = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: dict(live_payload))
    inplay = []
    monkeypatch.setattr(
        live_lifecycle,
        "_inplay_snapshot",
        lambda r, p: inplay.append((r["lifecycle_id"], p["fixture"]["status"]["short"])),
    )

    result = live_lifecycle.monitor()
    assert result["live_observations"] == 1
    updated = lstore.get_lifecycle(row["lifecycle_id"])
    assert updated["stage"] == "INPLAY_OBSERVATION_RECORDED"
    assert inplay == [(row["lifecycle_id"], "2H")]
    observations = lstore.get_observations(row["lifecycle_id"])
    assert observations and observations[0]["provider_status"] == "2H"


def test_monitor_does_not_record_finished_payload_as_live(monkeypatch):
    row = _seed(
        lifecycle_id="football:espn_soccer:401931998",
        canonical_fixture_key="espn_soccer:401931998",
        provider="espn_soccer",
        provider_fixture_id="401931998",
        stage="PREMATCH_SNAPSHOT_SAVED",
        kickoff_at=_iso(-4),
    )
    _save_snapshot(row)
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *a, **k: _finished_payload())
    monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda r, p: (_ for _ in ()).throw(AssertionError("no snapshot")))

    live_lifecycle.monitor()
    assert lstore.get_observations(row["lifecycle_id"]) == []
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "FINAL_RESULT_PENDING"


def test_inplay_snapshot_refuses_clockless_live_payload(monkeypatch):
    """A live status without a match clock must not be turned into a prediction."""
    row = _seed(
        lifecycle_id="football:espn_soccer:401931999",
        canonical_fixture_key="espn_soccer:401931999",
        provider="espn_soccer",
        provider_fixture_id="401931999",
        stage="INPLAY_OBSERVATION_RECORDED",
        kickoff_at=_iso(-1),
    )
    calls = []
    import main as app_main

    monkeypatch.setattr(app_main, "predict_fixture", lambda *a, **k: calls.append(a) or {"markets": {}})
    payload = {
        "fixture": {"id": 401931999, "date": row["kickoff_at"], "status": {"short": "LIVE", "elapsed": None}},
        "league": {"id": 39, "season": 2026},
        "teams": {"home": {"id": 1, "name": "A"}, "away": {"id": 2, "name": "B"}},
        "goals": {"home": 0, "away": 0},
    }

    assert live_lifecycle._inplay_snapshot(row, payload) is None
    assert calls == []
    observations = lstore.get_observations(row["lifecycle_id"])
    assert observations
    assert observations[0]["observed_fields"]["inplay_prediction"] == "unsupported_without_match_clock"


# ---------------------------------------------------------------------------
# Autonomous adoption of already-in-play fixtures
# ---------------------------------------------------------------------------

def _resolve_test_identity(name, provider, provider_id, league_id=None, sport="football"):
    return str(name).lower().replace(" ", "-")


def test_in_play_football_fixture_is_adopted_without_prematch_snapshot(monkeypatch):
    """A fixture discovered after kickoff enters at LIVE with no PRE_MATCH view."""
    payload = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    monkeypatch.setattr(
        live_lifecycle, "_live_fixtures", lambda sport: [payload] if sport == "football" else []
    )
    monkeypatch.setattr(team_identity, "resolve_canonical_team_id", _resolve_test_identity)
    generated = []
    monkeypatch.setattr(
        live_lifecycle,
        "_inplay_snapshot",
        lambda row, payload: generated.append((row["lifecycle_id"], row["stage"])),
    )

    result = live_lifecycle.adopt_live(sport="football")

    assert result["adopted"] == 1
    row = lstore.get_lifecycle_by_fixture("football", "espn_soccer:401931997")
    assert row is not None
    assert row["stage"] == "LIVE"
    assert row["home_team_id"] and row["away_team_id"]
    assert row["kickoff_at"].startswith("2026-11-29")
    assert generated == [(row["lifecycle_id"], "LIVE")]

    observations = lstore.get_observations(row["lifecycle_id"])
    adoptions = [o for o in observations if o["lifecycle_context"] == "live_adoption"]
    assert len(adoptions) == 1
    assert adoptions[0]["observed_fields"]["score"] == {"home": 2, "away": 1}
    assert adoptions[0]["observed_fields"]["clock"] == 89
    events = lstore.get_events(lifecycle_id=row["lifecycle_id"], event_type="fixture_adopted_live")
    assert len(events) == 1
    assert events[0]["detail"]["had_prematch_snapshot"] is False

    # The PRE_MATCH stages were never entered, so no PRE_MATCH snapshot exists.
    snapshots = storage.get_prediction_snapshots(fixture_id=401931997, sport="football")
    assert all((s.get("prediction_context") or "PRE_MATCH") != "PRE_MATCH" for s in snapshots)


def test_repeated_adoption_is_idempotent(monkeypatch):
    payload = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    monkeypatch.setattr(
        live_lifecycle, "_live_fixtures", lambda sport: [payload] if sport == "football" else []
    )
    monkeypatch.setattr(team_identity, "resolve_canonical_team_id", _resolve_test_identity)
    monkeypatch.setattr(live_lifecycle, "_inplay_snapshot", lambda row, payload: None)

    assert live_lifecycle.adopt_live(sport="football")["adopted"] == 1
    row = lstore.get_lifecycle_by_fixture("football", "espn_soccer:401931997")
    observation_count = len(lstore.get_observations(row["lifecycle_id"]))

    second = live_lifecycle.adopt_live(sport="football")
    assert second["adopted"] == 0
    assert second["already_tracked"] == 1
    again = lstore.get_lifecycle_by_fixture("football", "espn_soccer:401931997")
    assert again["lifecycle_id"] == row["lifecycle_id"]
    assert len(lstore.get_observations(row["lifecycle_id"])) == observation_count
    assert len(
        lstore.get_events(lifecycle_id=row["lifecycle_id"], event_type="fixture_adopted_live")
    ) == 1


def test_unresolved_identity_is_never_adopted(monkeypatch):
    payload = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    monkeypatch.setattr(
        live_lifecycle, "_live_fixtures", lambda sport: [payload] if sport == "football" else []
    )
    monkeypatch.setattr(team_identity, "resolve_canonical_team_id", lambda *a, **k: None)
    monkeypatch.setattr(
        live_lifecycle,
        "_inplay_snapshot",
        lambda row, payload: (_ for _ in ()).throw(AssertionError("no prediction")),
    )

    result = live_lifecycle.adopt_live(sport="football")

    assert result["adopted"] == 0
    assert result["unresolved"] == 1
    row = lstore.get_lifecycle_by_fixture("football", "espn_soccer:401931997")
    assert row["stage"] == "DISCOVERED"
    assert not row["home_team_id"]
    assert lstore.get_observations(row["lifecycle_id"]) == []


def test_adoption_refuses_a_payload_that_is_not_in_play():
    payload = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    payload["fixture"]["status"]["short"] = "FT"
    row = _seed(stage="TRACKED")

    with pytest.raises(live_lifecycle.LifecycleTransitionError):
        live_lifecycle._adopt_live_fixture(row, payload)
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "TRACKED"


def test_live_discovery_only_returns_configured_in_play_fixtures(monkeypatch):
    live_event = _espn_soccer_live_event()
    finished = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    finished["fixture"]["status"]["short"] = "FT"
    other_league = live_providers._espn_event_to_fixture(_espn_soccer_live_event(), 39)
    other_league["league"]["id"] = 99999
    monkeypatch.setattr(
        live_providers,
        "espn_soccer_fixtures",
        lambda day, league_ids=None: [
            live_providers._espn_event_to_fixture(live_event, 39),
            finished,
            other_league,
        ],
    )

    fixtures = live_lifecycle._live_fixtures("football")

    assert [f["fixture"]["id"] for f in fixtures] == [401931997]


# ---------------------------------------------------------------------------
# Basketball in-play model
# ---------------------------------------------------------------------------

def _prematch_basketball_contract(home=112.0, away=110.0):
    return {
        "insufficient_data": False,
        "is_live": False,
        "markets": {"expected_points": {"home": home, "away": away}},
        "model_inputs": {"historical_sample_count": {"home": 20, "away": 20}},
        "prediction_timestamp": "2026-11-29T01:30Z",
        "data_cutoff_timestamp": "2026-11-29T01:30Z",
    }


def _basketball_live_state(game, **overrides):
    import basketball_model

    state = {
        "status": game["status"]["short"],
        "period": game["status"]["period"],
        "clock_seconds": basketball_model.parse_clock_seconds(game["status"]["timer"]),
        "home_score": game["scores"]["home"]["total"],
        "away_score": game["scores"]["away"]["total"],
        "kickoff_at": game["date"],
        "observed_at": game["retrieved_at"],
    }
    state.update(overrides)
    return state


def test_basketball_live_model_conditions_on_current_score_and_clock():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    state = _basketball_live_state(game)

    pred = basketball_model.predict_live_game(
        game, state, pre_match_prediction=_prematch_basketball_contract()
    )

    assert pred["is_live"] is True
    assert pred["prediction_context"] == "LIVE"
    assert pred["model_version"] == basketball_model.LIVE_MODEL_VERSION
    assert pred["feature_version"] == basketball_model.LIVE_FEATURE_VERSION
    ml = pred["markets"]["moneyline"]
    assert abs(ml["home_win"] + ml["away_win"] - 1.0) < 1e-9
    assert 0.0 < ml["home_win"] < 1.0
    points = pred["markets"]["expected_points"]
    assert points["home"] >= 73
    assert points["away"] >= 60
    # A 13-point lead with ~18 minutes remaining must favour the leading team.
    assert ml["home_win"] > 0.5
    assert pred["markets"]["total_points"]["expected_total"] > 133
    inputs = pred["model_inputs"]
    assert inputs["live_state"]["remaining_seconds"] == 720 + 377
    assert inputs["live_state"]["overtime"] is False
    assert inputs["live_state"]["score_differential"] == 13
    assert inputs["data_cutoff_timestamp"] == "2026-11-29T01:30Z"
    assert inputs["input_completeness"] == 1.0
    assert inputs["provenance"]["provider"] == "espn_nba"


def test_basketball_live_model_is_monotonic_in_the_score():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract()
    leading = basketball_model.predict_live_game(
        game, _basketball_live_state(game), pre_match_prediction=prematch
    )
    trailing = basketball_model.predict_live_game(
        game,
        _basketball_live_state(game, home_score=50, away_score=90),
        pre_match_prediction=prematch,
    )

    assert leading["markets"]["moneyline"]["home_win"] > trailing["markets"]["moneyline"]["home_win"]
    assert trailing["markets"]["moneyline"]["away_win"] > 0.5


def test_basketball_live_model_handles_overtime_and_rejects_invalid_state():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract()

    overtime = basketball_model.predict_live_game(
        game,
        _basketball_live_state(
            game, status="OT", period=5, clock_seconds=180, home_score=100, away_score=100
        ),
        pre_match_prediction=prematch,
    )
    assert overtime["model_inputs"]["live_state"]["overtime"] is True
    assert overtime["model_inputs"]["live_state"]["remaining_seconds"] == 180
    assert 0.0 < overtime["markets"]["moneyline"]["home_win"] < 1.0

    invalid_states = [
        {"period": 3, "clock_seconds": 800},
        {"period": 0, "clock_seconds": 100},
        {"period": 4, "clock_seconds": 0},
        {"status": "FT"},
        {"home_score": None},
        {"home_score": -1},
        {"clock_seconds": None},
    ]
    for overrides in invalid_states:
        with pytest.raises(ValueError):
            basketball_model.predict_live_game(
                game,
                _basketball_live_state(game, **overrides),
                pre_match_prediction=prematch,
            )


def test_basketball_live_model_refuses_without_prematch_expectations():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    result = basketball_model.predict_live_game(
        game,
        _basketball_live_state(game),
        pre_match_prediction={
            "insufficient_data": True,
            "reason": "missing scoring statistics",
            "markets": {},
        },
    )
    assert result["is_live"] is False
    assert result["insufficient_data"] is True
    assert "missing scoring statistics" in result["reason"]


def test_basketball_in_play_snapshot_persists_live_prediction_idempotently(monkeypatch):
    import basketball_model

    payload = live_providers._espn_nba_game(_espn_nba_live_event())
    row = _seed(
        lifecycle_id="basketball:espn_nba:401910050",
        canonical_fixture_key="espn_nba:401910050",
        provider="espn_nba",
        provider_fixture_id="401910050",
        sport="basketball",
        league_id=12,
        season=2027,
        stage="LIVE",
        kickoff_at=payload["date"],
    )
    captured = {}

    def fake_predict_live(game, live_state, **kwargs):
        captured["live_state"] = live_state
        return {
            "is_live": True,
            "insufficient_data": False,
            "prediction_context": "LIVE",
            "home_team": "Home Five",
            "away_team": "Away Six",
            "markets": {
                "moneyline": {"home_win": 0.72, "away_win": 0.28},
                "total_points": {
                    "line": 224.5,
                    "expected_total": 231.0,
                    "over": 0.6,
                    "under": 0.4,
                },
            },
            "confidence": {"label": "Moderate"},
            "quality_gate": "PASS",
            "model_version": basketball_model.LIVE_MODEL_VERSION,
            "feature_version": basketball_model.LIVE_FEATURE_VERSION,
            "data_cutoff_timestamp": payload["retrieved_at"],
            "model_inputs": {"live_state": live_state},
        }

    monkeypatch.setattr(basketball_model, "predict_live_game", fake_predict_live)
    monkeypatch.setattr(live_lifecycle, "_calibrator", lambda *a, **k: None)
    monkeypatch.setattr(
        live_providers,
        "espn_nba_team_scoring",
        lambda *a, **k: {"points": {"for": {"average": {"all": 112.0}}, "against": {"average": {"all": 110.0}}}, "matches": 20, "games_played": 20},
    )

    snapshot_id = live_lifecycle._inplay_snapshot(row, payload)
    again = live_lifecycle._inplay_snapshot(row, payload)

    assert isinstance(snapshot_id, int)
    assert again == snapshot_id
    assert captured["live_state"]["period"] == 3
    assert captured["live_state"]["remaining_seconds"] == 720 + 377
    snapshots = storage.get_prediction_snapshots(fixture_id=401910050, sport="basketball")
    live = [s for s in snapshots if s.get("prediction_context") == "LIVE"]
    assert len(live) == 1
    assert live[0]["lifecycle_id"] == row["lifecycle_id"]
    assert live[0]["idempotency_key"]
    assert live[0]["model_inputs"]["live_state"]["period"] == 3


def test_basketball_in_play_snapshot_refuses_clockless_live_payload(monkeypatch):
    payload = live_providers._espn_nba_game(_espn_nba_live_event())
    payload["status"]["timer"] = None
    payload["status"]["displayClock"] = None
    row = _seed(
        lifecycle_id="basketball:espn_nba:401910051",
        canonical_fixture_key="espn_nba:401910051",
        provider="espn_nba",
        provider_fixture_id="401910051",
        sport="basketball",
        league_id=12,
        season=2027,
        stage="LIVE",
        kickoff_at=payload["date"],
    )
    assert live_lifecycle._inplay_snapshot(row, payload) is None
    observations = lstore.get_observations(row["lifecycle_id"])
    assert observations
    assert (
        observations[0]["observed_fields"]["inplay_prediction"]
        == "unsupported_without_clock"
    )


# ---------------------------------------------------------------------------
# Live time-dependent scoring corrections
# ---------------------------------------------------------------------------

def test_basketball_live_overtime_is_scored_from_the_regulation_rate():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract(home=112.0, away=110.0)

    ot_start = basketball_model.predict_live_game(
        game,
        _basketball_live_state(
            game, status="OT", period=5, clock_seconds=300, home_score=100, away_score=100
        ),
        pre_match_prediction=prematch,
    )
    remaining = ot_start["model_inputs"]["expected_remaining_points"]

    # Five overtime minutes are ~1/9.6 of a 48-minute game, not a full game.
    assert 8.0 < remaining["home"] < 16.0
    assert 8.0 < remaining["away"] < 16.0
    points = ot_start["markets"]["expected_points"]
    assert points["home"] == pytest.approx(100 + remaining["home"], abs=0.2)
    assert points["away"] == pytest.approx(100 + remaining["away"], abs=0.2)
    basis = ot_start["model_inputs"]["scoring_basis"]
    assert basis["method"] == "regulation_points_per_second"
    assert basis["overtime_uses_rate_not_full_game"] is True
    assert ot_start["model_inputs"]["pace"]["applied"] is False


def test_basketball_live_overtime_scales_with_the_overtime_clock():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract(home=112.0, away=110.0)

    def remaining_for(period, clock):
        pred = basketball_model.predict_live_game(
            game,
            _basketball_live_state(
                game, status="OT", period=period, clock_seconds=clock, home_score=100, away_score=100
            ),
            pre_match_prediction=prematch,
        )
        return pred["model_inputs"]["expected_remaining_points"]["home"]

    first_ot_full = remaining_for(5, 300)
    first_ot_late = remaining_for(5, 60)
    second_ot_full = remaining_for(6, 300)

    assert first_ot_late < first_ot_full / 4
    # A second overtime starts from the same scoring rate, not a larger one.
    assert second_ot_full == pytest.approx(first_ot_full, abs=0.2)


def test_basketball_live_probabilities_stay_bounded_late_in_the_game():
    import math

    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract()

    tight = basketball_model.predict_live_game(
        game,
        _basketball_live_state(game, period=4, clock_seconds=4, home_score=101, away_score=100),
        pre_match_prediction=prematch,
    )
    ml = tight["markets"]["moneyline"]
    assert abs(ml["home_win"] + ml["away_win"] - 1.0) < 1e-9
    assert math.isfinite(ml["home_win"])
    # A one-possession game with four seconds left is not a certainty.
    assert 0.5 < ml["home_win"] < 0.99

    tied = basketball_model.predict_live_game(
        game,
        _basketball_live_state(game, period=4, clock_seconds=4, home_score=100, away_score=100),
        pre_match_prediction=prematch,
    )
    assert 0.49 < tied["markets"]["moneyline"]["home_win"] < 0.51
    assert tied["model_inputs"]["probability_basis"]["margin_std_dev"] >= basketball_model.MARGIN_SD_FLOOR


def test_basketball_live_refuses_contradictory_or_exhausted_game_state():
    import basketball_model

    game = live_providers._espn_nba_game(_espn_nba_live_event())
    prematch = _prematch_basketball_contract()

    for overrides in (
        {"period": 5, "clock_seconds": 301},
        {"period": 6, "clock_seconds": None},
        {"period": 5, "clock_seconds": 0},
        {"period": 4, "clock_seconds": -1},
        {"period": True, "clock_seconds": 100},
    ):
        with pytest.raises(ValueError):
            basketball_model.predict_live_game(
                game,
                _basketball_live_state(game, **overrides),
                pre_match_prediction=prematch,
            )


def test_football_live_model_scores_extra_time_against_120_minutes():
    import live_model

    # Continuous extra-time clock: 105 minutes played means 15 minutes left.
    continuous = live_model.live_market_probabilities(1.4, 1.1, 105, "ET", 1, 1)
    assert continuous["minutes_remaining_estimate"] == 15
    assert continuous["expected_additional_goals"]["home"] == pytest.approx(1.4 * 15 / 90, abs=0.01)

    # Provider that restarts the clock at the beginning of extra time.
    restarted = live_model.live_market_probabilities(1.4, 1.1, 15, "ET", 1, 1)
    assert restarted["minutes_remaining_estimate"] == 15

    # Break before extra time: the full extra period is still to play.
    assert live_model.live_market_probabilities(1.4, 1.1, 90, "BT", 1, 1)[
        "minutes_remaining_estimate"
    ] == 30

    with pytest.raises(ValueError):
        live_model.live_market_probabilities(1.4, 1.1, 60, "ET", 1, 1)


def test_football_live_model_penalty_shootout_leaves_no_open_play():
    import live_model

    markets = live_model.live_market_probabilities(1.4, 1.1, 120, "P", 2, 1)
    assert markets["minutes_remaining_estimate"] == 0
    assert markets["expected_additional_goals"] == {"home": 0.0, "away": 0.0}
    result = markets["match_result"]
    assert result["home_win"] == pytest.approx(1.0)
    assert result["draw"] == pytest.approx(0.0)
    assert result["away_win"] == pytest.approx(0.0)


def test_football_live_model_keeps_stoppage_time_within_regulation():
    import live_model

    assert live_model.remaining_minutes(93, "2H") == 1
    assert live_model.remaining_minutes(None, "2H") == 90
    assert live_model.remaining_minutes(None, "HT") == 45


def _live_basketball_snapshot(row):
    return storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="basketball",
        league_id=row["league_id"],
        season=row["season"],
        canonical_home_id=row["home_team_id"],
        canonical_away_id=row["away_team_id"],
        home_team="Home Five",
        away_team="Away Six",
        kickoff_at=row["kickoff_at"],
        prediction_context="LIVE",
        data_cutoff_timestamp=_iso(0),
        markets={
            "moneyline": {"home_win": 0.72, "away_win": 0.28},
            "total_points": {"line": 224.5, "expected_total": 221.0, "over": 0.45, "under": 0.55},
        },
        confidence={"label": "Moderate"},
        quality_gate="PASS",
        reason_codes=[],
        prediction_record={"fixture_id": int(row["provider_fixture_id"])},
        idempotency_key=f"{row['lifecycle_id']}:LIVE:{row['kickoff_at']}",
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"live_state": {"period": 4, "clock_seconds": 449}},
    )


def test_verify_results_grades_completed_in_play_fixture_and_defers_live_one(monkeypatch):
    game = live_providers._espn_nba_game(_espn_nba_live_event())
    fixture_id = game["id"]
    finished = live_providers._espn_nba_game(_espn_nba_live_event())
    finished["status"] = {"short": "FT", "period": 4, "timer": "0.0", "long": "Final"}
    finished["scores"] = {"home": {"total": 111}, "away": {"total": 104}}

    row = _seed(
        lifecycle_id=f"basketball:espn_nba:{fixture_id}",
        canonical_fixture_key=f"espn_nba:{fixture_id}",
        provider="espn_nba",
        provider_fixture_id=str(fixture_id),
        sport="basketball",
        league_id=game["league"]["id"],
        season=game["league"]["season"],
        stage="INPLAY_OBSERVATION_RECORDED",
        kickoff_at=game["date"],
    )
    snapshot_id = _live_basketball_snapshot(row)

    # Still in play: verification leaves the tracked live state untouched.
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *args, **kwargs: game)
    still_live = live_lifecycle.verify_results()
    assert still_live["deferred_in_play"] == 1
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "INPLAY_OBSERVATION_RECORDED"
    assert [k for k in _grading_keys() if k.startswith(f"{snapshot_id}:")] == []

    # Provider reports the final score: the adopted LIVE prediction is graded.
    monkeypatch.setattr(live_lifecycle, "_fetch_result", lambda *args, **kwargs: finished)
    monkeypatch.setattr(storage, "save_verified_live_result", lambda **kwargs: {"saved": True})
    verified = live_lifecycle.verify_results()
    assert verified["verified"] == 1
    assert verified["graded_rows"] == 1
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "HISTORICAL_RECORD_UPDATED"
    graded = [k for k in _grading_keys() if k.startswith(f"{snapshot_id}:")]
    assert graded, "the LIVE snapshot must be graded against the verified final score"
    assert any("moneyline" in key for key in graded)

    # Idempotent: a repeat run cannot duplicate the LIVE grading rows.
    again = live_lifecycle.verify_results()
    assert again["graded_rows"] == 0
    assert [k for k in _grading_keys() if k.startswith(f"{snapshot_id}:")] == graded


# ---------------------------------------------------------------------------
# Telegram weekly listing and empty-result diagnostics
# ---------------------------------------------------------------------------

def test_week_request_lists_every_named_sport_over_a_seven_day_window():
    """'whole week' must be a forward window and must not drop a named sport."""
    _seed(
        lifecycle_id="football:api_football:9101",
        canonical_fixture_key="api_football:9101",
        provider_fixture_id="9101",
        kickoff_at=_iso(2),
    )
    _seed(
        lifecycle_id="basketball:espn_basketball:9102",
        canonical_fixture_key="espn_basketball:9102",
        sport="basketball",
        provider="espn_basketball",
        provider_fixture_id="9102",
        league_id=12,
        home_team_id="hornets",
        away_team_id="wizards",
        kickoff_at=_iso(4),
    )

    params = telegram_bot.parse_operation_parameters(
        "fixtures", "List up coming tracked football and basketball fixtures the whole week"
    )
    assert params["sports"] == ["football", "basketball"]
    assert params["is_next_query"] is True
    assert params["days_ahead"] == 7

    message = telegram_bot.handle_fixtures_op(params)
    assert "Arsenal vs Chelsea" in message
    assert "Hornets vs Wizards" in message
    # Both sports are answered in one reply, football first.
    assert message.index("Football Fixtures") < message.index("Basketball Games")


def test_fixture_diagnostics_all_dates_count_is_not_date_scoped():
    """The 'all dates' line must be a real count, not the requested day's rows."""
    _seed(
        lifecycle_id="football:api_football:9201",
        canonical_fixture_key="api_football:9201",
        provider_fixture_id="9201",
        kickoff_at=_iso(72),
    )
    _seed(
        lifecycle_id="football:api_football:9202",
        canonical_fixture_key="api_football:9202",
        provider_fixture_id="9202",
        kickoff_at=_iso(72 + 24 * 37),
    )
    target_day = (time_utils.local_today() + dt.timedelta(days=3)).isoformat()

    diag = live_lifecycle.diagnostics("football", date_str=target_day, horizon_days=7)
    assert diag["total"] == 2
    assert diag["on_date"] == 1
    assert diag["tracked"] == 1
    assert diag["tracked_in_horizon"] == 1

    text = telegram_bot._fixture_diagnostics_text("football", target_day, None, 7)
    assert "Persisted football fixtures (all dates): 2" in text
    assert "Tracked within the next 7 days: 1" in text


# ---------------------------------------------------------------------------
# D. Honest prediction coverage accounting
# ---------------------------------------------------------------------------

def _coverage_seed(index, **overrides):
    day = _iso(30)[:10]
    return _seed(
        lifecycle_id=f"football:api_football:cov{index}",
        canonical_fixture_key=f"api_football:cov{index}",
        provider_fixture_id=str(9500 + index),
        kickoff_at=f"{day}T18:00:00+00:00",
        **overrides,
    )


def _coverage_prematch(monkeypatch, handler, index=0):
    row = _coverage_seed(index)
    monkeypatch.setattr(live_lifecycle, "_prematch_football", handler)
    return row, live_lifecycle.prematch(
        limit=None, sport="football", date_str=time_utils.to_local_datetime(row["kickoff_at"]).date().isoformat()
    )


def test_scanned_window_without_a_prediction_is_not_complete_coverage(monkeypatch):
    """A fully scanned queue is not a fully evaluated population."""
    row, result = _coverage_prematch(
        monkeypatch,
        lambda candidate: live_lifecycle._fail(
            candidate,
            RuntimeError("model refused to produce a prediction"),
            "model_error",
            max_retries=live_lifecycle.MAX_PREMATCH_RETRIES,
        ),
    )
    assert result["window_exhausted"] is True
    assert result["eligible"] == 1
    assert result["evaluated"] == 0
    assert result["failed_predictions"] == 1
    assert result["unevaluated"] == 1
    assert result["failure_reasons"] == {"MODEL_NOT_READY": 1}
    assert result["prediction_coverage_complete"] is False
    assert result["coverage_complete"] is False
    outcome = result["outcomes"][0]
    assert outcome["fixture_id"] == row["provider_fixture_id"]
    assert outcome["evaluation_attempted"] is True


def test_processing_exception_is_a_fixture_level_coverage_failure(monkeypatch):
    def explode(_row):
        raise RuntimeError("snapshot write exploded")

    row, result = _coverage_prematch(monkeypatch, explode)
    assert result["stage_failures"]
    assert result["failed_predictions"] == 1
    assert result["prediction_coverage_complete"] is False
    assert result["coverage_complete"] is False
    reason = result["outcomes"][0]
    assert reason["reason_code"] == "PROCESSING_ERROR"
    assert row["lifecycle_id"] == reason["lifecycle_id"]
    assert "snapshot write exploded" in (reason["detail"] or "")


def test_quota_exhaustion_blocks_a_complete_coverage_claim(monkeypatch):
    _row, result = _coverage_prematch(
        monkeypatch,
        lambda candidate: live_lifecycle._fail(
            candidate,
            RuntimeError("provider quota exceeded for today"),
            "provider_error",
            max_retries=live_lifecycle.MAX_PREMATCH_RETRIES,
        ),
    )
    assert result["quota_exhausted"] is True
    assert result["failure_reasons"].get("QUOTA_EXHAUSTED") == 1
    assert result["prediction_coverage_complete"] is False
    assert result["coverage_complete"] is False


def test_retry_deferred_eligible_fixture_keeps_coverage_incomplete(monkeypatch):
    row = _coverage_seed(10)
    lstore.update_lifecycle(row["lifecycle_id"], next_retry_at=_iso(2))
    called = []
    monkeypatch.setattr(live_lifecycle, "_prematch_football", lambda candidate: called.append(candidate))
    result = live_lifecycle.prematch(
        limit=None, sport="football", date_str=time_utils.to_local_datetime(row["kickoff_at"]).date().isoformat()
    )
    assert called == []
    assert result["retry_deferred"] == 1
    assert result["eligible_population_complete"] is False
    assert result["prediction_coverage_complete"] is False
    assert result["unevaluated"] == 1
    assert any(outcome["reason_code"] == "RETRY_DEFERRED" for outcome in result["outcomes"])


def test_retry_exhausted_eligible_fixture_stays_visible_as_a_failure(monkeypatch):
    row = _coverage_seed(11)
    lstore.update_lifecycle(
        row["lifecycle_id"],
        retry_count=live_lifecycle.MAX_PREMATCH_RETRIES,
        error_class="model_error",
        error_state="model refused",
    )
    called = []
    monkeypatch.setattr(live_lifecycle, "_prematch_football", lambda candidate: called.append(candidate))
    result = live_lifecycle.prematch(
        limit=None, sport="football", date_str=time_utils.to_local_datetime(row["kickoff_at"]).date().isoformat()
    )
    assert called == []
    assert result["retry_exhausted"] == 1
    assert result["eligible_population_complete"] is False
    assert result["prediction_coverage_complete"] is False
    assert result["failure_reasons"].get("RETRY_EXHAUSTED") == 1


def test_ineligible_outcome_is_an_exclusion_not_a_failed_prediction(monkeypatch):
    _row, result = _coverage_prematch(
        monkeypatch,
        lambda candidate: {
            **candidate,
            "error_class": "kickoff_passed",
            "error_state": "kickoff_passed_before_prematch",
        },
    )
    assert result["ineligible_excluded"] == 1
    assert result["failed_predictions"] == 0
    assert result["error_classes"] == {}
    assert result["prediction_coverage_complete"] is True


def test_fully_processed_eligible_population_is_complete_coverage(monkeypatch):
    _row, result = _coverage_prematch(
        monkeypatch,
        lambda candidate: {**candidate, "stage": "PREMATCH_SNAPSHOT_SAVED", "snapshot_id": 1},
    )
    assert result["window_exhausted"] is True
    assert result["evaluated"] == 1
    assert result["failed_predictions"] == 0
    assert result["unevaluated"] == 0
    assert result["eligible_population_complete"] is True
    assert result["prediction_coverage_complete"] is True
    assert result["coverage_complete"] is True


def test_one_failed_fixture_keeps_a_scanned_population_incomplete(monkeypatch):
    day = _iso(30)[:10]
    rows = [
        _seed(
            lifecycle_id=f"football:api_football:mix{index}",
            canonical_fixture_key=f"api_football:mix{index}",
            provider_fixture_id=str(9700 + index),
            kickoff_at=f"{day}T18:00:00+00:00",
        )
        for index in range(2)
    ]

    def handler(candidate):
        if candidate["provider_fixture_id"] == rows[1]["provider_fixture_id"]:
            return live_lifecycle._fail(
                candidate, RuntimeError("model error"), "model_error",
                max_retries=live_lifecycle.MAX_PREMATCH_RETRIES,
            )
        return {**candidate, "stage": "PREMATCH_SNAPSHOT_SAVED", "snapshot_id": 1}

    monkeypatch.setattr(live_lifecycle, "_prematch_football", handler)
    result = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert result["window_exhausted"] is True
    assert result["evaluated"] == 1
    assert result["failed_predictions"] == 1
    assert result["eligible_population_complete"] is True
    assert result["prediction_coverage_complete"] is False
    assert result["coverage_complete"] is False


def test_discovery_local_day_boundary_helper():
    date_str = "2025-01-15"
    start, end = time_utils.local_date_bounds_utc(date_str)
    grace_end = end + dt.timedelta(hours=6)
    epsilon = dt.timedelta(microseconds=1)

    assert live_lifecycle._in_discovery_local_day(start.isoformat(), date_str) is True
    assert live_lifecycle._in_discovery_local_day((start - epsilon).isoformat(), date_str) is False
    assert live_lifecycle._in_discovery_local_day((end - epsilon).isoformat(), date_str) is True
    assert live_lifecycle._in_discovery_local_day(end.isoformat(), date_str) is True
    assert live_lifecycle._in_discovery_local_day((grace_end - epsilon).isoformat(), date_str) is True
    assert live_lifecycle._in_discovery_local_day(grace_end.isoformat(), date_str) is False
    assert live_lifecycle._in_discovery_local_day((grace_end + dt.timedelta(seconds=1)).isoformat(), date_str) is False
    assert live_lifecycle._in_discovery_local_day("not-a-timestamp", date_str) is False
    assert live_lifecycle._in_discovery_local_day(None, date_str) is False


def test_football_discovery_call_site_applies_boundary(monkeypatch):
    date_str = "2025-01-15"
    _start, end = time_utils.local_date_bounds_utc(date_str)
    included = end.isoformat()
    excluded = (end + dt.timedelta(hours=6, seconds=1)).isoformat()

    def fake_discover(*args, **kwargs):
        return {
            "fixtures": [
                {
                    "fixture": {"id": 1, "date": included},
                    "league": {"id": 39},
                    "teams": {"home": {"id": 1, "name": "Home"}, "away": {"id": 2, "name": "Away"}},
                    "provider_provenance": {"provider": "espn_soccer"},
                },
                {
                    "fixture": {"id": 2, "date": excluded},
                    "league": {"id": 39},
                    "teams": {"home": {"id": 3, "name": "Home2"}, "away": {"id": 4, "name": "Away2"}},
                    "provider_provenance": {"provider": "espn_soccer"},
                },
            ],
            "attempts": [],
            "merged_count": 0,
            "unmatched": [],
            "unmatched_count": 0,
            "conflicts": [],
            "errors": [],
        }

    monkeypatch.setattr("fixture_merger.discover", fake_discover)
    result = live_lifecycle._football_fixtures_for_date(date_str)
    assert len(result["fixtures"]) == 1
    assert (result["fixtures"][0].get("fixture") or {}).get("id") == 1


def test_basketball_discovery_call_site_applies_boundary(monkeypatch):
    date_str = "2025-01-15"
    _start, end = time_utils.local_date_bounds_utc(date_str)
    included = end.isoformat()
    excluded = (end + dt.timedelta(hours=6, seconds=1)).isoformat()

    def fake_discover(*args, **kwargs):
        return {
            "fixtures": [
                {"date": included, "league": {"id": 12}},
                {"date": excluded, "league": {"id": 12}},
            ],
            "attempts": [],
            "merged_count": 0,
            "unmatched": [],
            "unmatched_count": 0,
            "conflicts": [],
            "errors": [],
        }

    monkeypatch.setattr("fixture_merger.discover", fake_discover)
    result = live_lifecycle._basketball_games_for_date(date_str)
    assert len(result["games"]) == 1
    assert result["games"][0].get("date") == included
