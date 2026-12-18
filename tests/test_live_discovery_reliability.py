"""Regression coverage for live discovery tracking, reporting and performance."""

import datetime as dt

import pytest

import lifecycle_storage as lstore
import live_lifecycle
import storage
import team_identity
import telegram_bot
import time_utils


def _empty_day():
    return {
        "fixtures": [],
        "games": [],
        "errors": [],
        "attempts": [],
        "providers_used": [],
        "merged": 0,
        "unmatched": 0,
        "conflicts": [],
    }


def _football_fixture(
    fixture_id,
    *,
    day=None,
    home="Arsenal",
    away="Chelsea",
    home_id=1,
    away_id=2,
    provider="espn_soccer",
    league_id=39,
):
    day = day or (time_utils.local_today() + dt.timedelta(days=1)).isoformat()
    return {
        "fixture": {
            "id": fixture_id,
            "date": f"{day}T15:00:00+00:00",
            "status": {"short": "NS"},
        },
        "league": {"id": league_id, "season": 2026},
        "teams": {
            "home": {"id": home_id, "name": home},
            "away": {"id": away_id, "name": away},
        },
        "provider_provenance": {"provider": provider},
    }


def _discover_with_rows(monkeypatch, rows_by_fixture, duplicate_ids=()):
    fixtures = [_football_fixture(int(fid)) for fid in rows_by_fixture]
    fixtures.extend(_football_fixture(int(fid)) for fid in duplicate_ids)

    def fake_football(_day):
        return {**_empty_day(), "fixtures": fixtures}

    def fake_basketball(_day):
        return _empty_day()

    def fake_persist(identity):
        return dict(rows_by_fixture[identity["provider_fixture_id"]])

    monkeypatch.setattr(live_lifecycle, "_football_fixtures_for_date", fake_football)
    monkeypatch.setattr(live_lifecycle, "_basketball_games_for_date", fake_basketball)
    monkeypatch.setattr(live_lifecycle, "_persist_identity", fake_persist)
    monkeypatch.setattr(live_lifecycle, "_record_identity_event", lambda *a, **k: None)
    return live_lifecycle.discover("football", horizon_days=0)


def _row(fixture_id, stage):
    return {
        "lifecycle_id": f"football:espn_soccer:{fixture_id}",
        "stage": stage,
        "home_team_id": "arsenal",
        "away_team_id": "chelsea",
    }


# ---------------------------------------------------------------------------
# R1: tracked counter uses the approved active-stage set
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage", live_lifecycle.ACTIVE_TRACKED_STAGES)
def test_each_approved_active_stage_counts_as_tracked(monkeypatch, stage):
    result = _discover_with_rows(monkeypatch, {"1": _row("1", stage)})
    assert result["tracked"] == 1


@pytest.mark.parametrize(
    "stage",
    [
        "FINAL_RESULT_VERIFIED",
        "PREDICTION_GRADED",
        "HISTORICAL_RECORD_UPDATED",
        "MODEL_EVALUATED",
        "LEARNING_UPDATE_COMPLETED",
        "UNKNOWN_STAGE",
        "",
        None,
        "tracked",
    ],
)
def test_terminal_and_unknown_stages_do_not_count_as_tracked(monkeypatch, stage):
    result = _discover_with_rows(monkeypatch, {"1": _row("1", stage)})
    assert result["tracked"] == 0


def test_duplicate_provider_records_do_not_inflate_tracked_count(monkeypatch):
    rows = {
        "1": _row("1", "TRACKED"),
        "2": _row("2", "PREMATCH_SNAPSHOT_SAVED"),
    }
    result = _discover_with_rows(monkeypatch, rows, duplicate_ids=("1", "2", "1"))
    assert result["discovered"] == 2
    assert result["tracked"] == 2


# ---------------------------------------------------------------------------
# R2: truthful discovery and Telegram reporting
# ---------------------------------------------------------------------------


def test_discovery_reports_truthful_metrics_and_deferred_placeholders(monkeypatch):
    day = time_utils.local_today().isoformat()
    real = _football_fixture(101, day=day)
    duplicate = _football_fixture(101, day=day)
    placeholder = _football_fixture(
        102, day=day, home="TBD", away="TBD", home_id=-1, away_id=-2
    )
    attempts = [{"provider": "espn_soccer", "outcome": "success", "count": 3}]
    errors = ["espn_soccer [day]: timeout"]

    def fake_football(_day):
        return {
            **_empty_day(),
            "fixtures": [real, duplicate, placeholder],
            "attempts": attempts,
            "providers_used": ["espn_soccer"],
            "errors": errors,
        }

    monkeypatch.setattr(live_lifecycle, "_football_fixtures_for_date", fake_football)
    monkeypatch.setattr(live_lifecycle, "_basketball_games_for_date", lambda _d: _empty_day())
    monkeypatch.setattr(
        live_lifecycle,
        "_canonical_team_id",
        lambda name, *a, **k: {"Arsenal": "arsenal", "Chelsea": "chelsea"}.get(name),
    )

    result = live_lifecycle.discover("football", horizon_days=0, start_date=day)

    assert result["discovered"] == 1
    assert result["new_fixtures"] == 1
    assert result["rediscovered_fixtures"] == 0
    assert result["tracked"] == 1
    assert result["deferred_placeholders"] == 1
    assert result["deferred_placeholder_records"] == 1
    assert result["provider_records_processed"] == 3
    assert result["provider_record_counts"] == {"espn_soccer": 3}
    assert result["persistence_attempts"] == 3
    assert result["rows_inserted"] == 2
    assert result["rows_unchanged"] == 1
    assert result["provider_error_count"] == 1
    assert result["status"] == "partial"
    assert {
        "provider_acquisition",
        "identity_resolution",
        "persistence",
        "total",
    } <= set(result["timings_ms"])

    second = live_lifecycle.discover("football", horizon_days=0, start_date=day)
    assert second["new_fixtures"] == 0
    assert second["rediscovered_fixtures"] == 1
    assert second["rows_inserted"] == 0
    assert second["rows_updated"] == 1
    assert second["rows_unchanged"] == 2


def test_discovery_summary_reports_counts_units_and_timing():
    text = telegram_bot._discovery_summary_text(
        {
            "status": "partial",
            "discovered": 5,
            "new_fixtures": 3,
            "rediscovered_fixtures": 2,
            "provider_records_processed": 8,
            "provider_record_counts": {"espn_soccer": 8},
            "persistence_attempts": 8,
            "rows_inserted": 3,
            "rows_updated": 2,
            "rows_unchanged": 3,
            "tracked": 4,
            "deferred_placeholders": 1,
            "unresolved": 1,
            "provider_error_count": 2,
            "errors": ["espn_soccer timeout"],
            "timings_ms": {
                "provider_acquisition": 1200,
                "identity_resolution": 500,
                "persistence": 2000,
                "total": 3700,
            },
        }
    )
    assert "Status: partial" in text
    assert "Unique fixtures: 5 (new: 3, rediscovered: 2)" in text
    assert "Provider records processed: 8" in text
    assert "Persistence attempts: 8; rows inserted: 3, updated: 2, unchanged: 3" in text
    assert "Active tracked: 4" in text
    assert "Deferred placeholders: 1" in text
    assert "Provider counts: espn_soccer=8" in text
    assert "Provider errors: 2" in text
    assert "acquisition 1.2s" in text
    assert "identity 0.5s" in text
    assert "persistence 2.0s" in text
    assert "total 3.7s" in text


def test_deferred_placeholders_are_not_reported_as_provider_failures():
    text = telegram_bot._discovery_summary_text(
        {
            "status": "success",
            "discovered": 0,
            "deferred_placeholders": 2,
            "provider_error_count": 0,
        }
    )
    assert "Deferred placeholders: 2" in text
    assert "Fixtures discovered but deferred" in text
    assert "Provider errors" not in text


def test_provider_errors_are_visible_in_discovery_summary():
    text = telegram_bot._discovery_summary_text(
        {
            "status": "failed",
            "discovered": 0,
            "provider_error_count": 1,
            "errors": ["espn_soccer timeout"],
        }
    )
    assert "Status: failed" in text
    assert "Provider errors: 1" in text
    assert "espn_soccer timeout" in text


def test_empty_date_and_empty_rolling_window_are_distinguished():
    date_text = telegram_bot._fixture_diagnostics_text(
        "football", "2026-12-20", None, None, query_kind="date"
    )
    window_text = telegram_bot._fixture_diagnostics_text(
        "football", "2026-12-20", None, 7, query_kind="window"
    )
    assert "Requested date: no fixtures available for 2026-12-20" in date_text
    assert "Rolling window: no fixtures discovered in the next 7 days" in window_text
    assert "Rolling window" not in date_text
    assert "Requested date" not in window_text


def test_persisted_but_not_prediction_eligible_is_distinguished():
    text = telegram_bot._prediction_diagnostics_text(
        {},
        {
            "discovered": 2,
            "new_fixtures": 2,
            "persisted": 2,
            "tracked": 2,
            "deferred_placeholders": 0,
            "timings_ms": {},
        },
        {
            "eligible": 0,
            "processed": 0,
            "snapshots_saved": 0,
            "status": "partial",
            "prediction_coverage_complete": False,
        },
    )
    assert "Persisted but not yet prediction-eligible" in text
    assert "Pre-match processing incomplete" in text
    assert "Pre-match Status: partial" in text


def test_partial_prematch_totals_never_claim_complete_success():
    partial = telegram_bot._prediction_totals_text(
        "football",
        {
            "discovery": {"discovered": 2, "tracked": 2, "deferred_placeholders": 0},
            "prematch": {
                "status": "partial",
                "eligible": 2,
                "processed": 2,
                "snapshots_saved": 1,
                "prediction_coverage_complete": False,
            },
            "counts": {"tracked": 2},
        },
        1,
    )
    assert "Pre-match status: partial" in partial
    assert "Pre-match processing incomplete" in partial

    complete = telegram_bot._prediction_totals_text(
        "football",
        {
            "discovery": {"discovered": 2, "tracked": 2, "deferred_placeholders": 0},
            "prematch": {
                "status": "success",
                "eligible": 2,
                "processed": 2,
                "snapshots_saved": 2,
                "prediction_coverage_complete": True,
            },
            "counts": {"tracked": 2},
        },
        2,
    )
    assert "Pre-match status: success" in complete
    assert "incomplete" not in complete


def test_prematch_status_reflects_failure_partial_and_success():
    assert telegram_bot._prematch_status({"stage_failures": [{"error": "boom"}]}) == "failed"
    assert telegram_bot._prematch_status({"prediction_coverage_complete": False}) == "partial"
    assert telegram_bot._prematch_status({"prediction_coverage_complete": True}) == "success"


def test_cancelled_prematch_is_reported_as_incomplete_not_success():
    diagnostics = telegram_bot._prediction_diagnostics_text(
        {},
        {"discovered": 1, "persisted": 1, "tracked": 1},
        {"eligible": 1, "processed": 0, "snapshots_saved": 0, "status": "cancelled"},
    )
    assert "Pre-match processing cancelled" in diagnostics
    totals = telegram_bot._prediction_totals_text(
        "football",
        {
            "discovery": {"discovered": 1, "tracked": 1},
            "prematch": {
                "status": "cancelled",
                "eligible": 1,
                "processed": 0,
                "snapshots_saved": 0,
            },
            "counts": {"tracked": 1},
        },
        0,
    )
    assert "Pre-match status: cancelled" in totals
    assert "was cancelled" in totals
    assert "Pre-match processing incomplete" not in totals


# ---------------------------------------------------------------------------
# R4: discovery reuses one connection and keeps identity caching/dedupe
# ---------------------------------------------------------------------------


def _seed_team_identities():
    for i in range(12):
        name = f"Team {i}"
        storage.save_team_identity(
            sport="football",
            canonical_id=f"football_team_team_{i}",
            provider="espn_soccer",
            provider_team_id=str(1000 + i),
            normalized_name=team_identity.normalize_team_name(name),
            display_name=name,
            league_id=39,
        )
    for i in range(6):
        name = f"Basket {i}"
        storage.save_team_identity(
            sport="basketball",
            canonical_id=f"basketball_team_basket_{i}",
            provider="espn_nba",
            provider_team_id=str(2000 + i),
            normalized_name=team_identity.normalize_team_name(name),
            display_name=name,
            league_id=12,
        )


def test_discovery_reuses_connection_and_preserves_dedupe(monkeypatch):
    _seed_team_identities()
    days = [
        (time_utils.local_today() + dt.timedelta(days=offset)).isoformat()
        for offset in range(7)
    ]

    def fake_football(day):
        day_index = days.index(day)
        fixtures = []
        for i in range(6):
            home = (i * 2) % 12
            away = (i * 2 + 1) % 12
            fixtures.append(
                {
                    "fixture": {
                        "id": 500000 + day_index * 100 + i,
                        "date": f"{day}T15:00:00+00:00",
                        "status": {"short": "NS"},
                    },
                    "league": {"id": 39, "season": 2026},
                    "teams": {
                        "home": {"id": 1000 + home, "name": f"Team {home}"},
                        "away": {"id": 1000 + away, "name": f"Team {away}"},
                    },
                    "provider_provenance": {"provider": "espn_soccer"},
                }
            )
        return {**_empty_day(), "fixtures": fixtures + [dict(f) for f in fixtures]}

    def fake_basketball(day):
        day_index = days.index(day)
        games = []
        for i in range(3):
            home = (i * 2) % 6
            away = (i * 2 + 1) % 6
            games.append(
                {
                    "id": 600000 + day_index * 100 + i,
                    "date": f"{day}T20:00:00+00:00",
                    "league": {"id": 12, "season": 2026},
                    "teams": {
                        "home": {"id": 2000 + home, "name": f"Basket {home}"},
                        "away": {"id": 2000 + away, "name": f"Basket {away}"},
                    },
                    "provider_provenance": {"provider": "espn_nba"},
                    "status": {"short": "NS"},
                }
            )
        return {**_empty_day(), "games": games + [dict(g) for g in games]}

    monkeypatch.setattr(live_lifecycle, "_football_fixtures_for_date", fake_football)
    monkeypatch.setattr(live_lifecycle, "_basketball_games_for_date", fake_basketball)

    counts = {
        "connect": 0,
        "record_event": 0,
        "resolve_calls": 0,
        "resolve_uncached": 0,
    }
    real_connect = storage._connect

    def counted_connect():
        counts["connect"] += 1
        return real_connect()

    monkeypatch.setattr(storage, "_connect", counted_connect)
    real_record_event = lstore.record_event

    def counted_record_event(*args, **kwargs):
        counts["record_event"] += 1
        return real_record_event(*args, **kwargs)

    monkeypatch.setattr(lstore, "record_event", counted_record_event)
    real_resolve = team_identity.resolve_canonical_team_id
    real_resolve_uncached = team_identity._resolve_canonical_team_id

    def counted_resolve(*args, **kwargs):
        counts["resolve_calls"] += 1
        return real_resolve(*args, **kwargs)

    def counted_resolve_uncached(*args, **kwargs):
        counts["resolve_uncached"] += 1
        return real_resolve_uncached(*args, **kwargs)

    monkeypatch.setattr(team_identity, "resolve_canonical_team_id", counted_resolve)
    monkeypatch.setattr(team_identity, "_resolve_canonical_team_id", counted_resolve_uncached)

    result = live_lifecycle.discover(horizon_days=6)
    assert result["discovered"] == 63
    assert result["new_fixtures"] == 63
    assert result["tracked"] == 63
    assert result["persistence_attempts"] == 126
    assert result["rows_inserted"] == 63
    assert result["rows_unchanged"] == 63
    assert counts["connect"] <= 10
    assert counts["record_event"] <= 63
    assert counts["resolve_uncached"] == 18
    assert counts["resolve_calls"] == 252

    rows = lstore.list_lifecycles(limit=1000)
    assert len(rows) == 63
    assert len({row["lifecycle_id"] for row in rows}) == 63
    assert {row["stage"] for row in rows} == {"TRACKED"}

    for key in counts:
        counts[key] = 0
    second = live_lifecycle.discover(horizon_days=6)
    assert second["discovered"] == 63
    assert second["new_fixtures"] == 0
    assert second["rediscovered_fixtures"] == 63
    assert second["rows_inserted"] == 0
    assert second["rows_unchanged"] == 126
    assert counts["connect"] <= 10
    assert counts["record_event"] <= 63
    assert len(lstore.list_lifecycles(limit=1000)) == 63
