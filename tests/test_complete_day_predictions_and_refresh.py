"""Regression coverage for the complete-day prediction and refresh repairs.

These tests pin the behaviours that produced the two production incidents:

* ``Predict today football games`` returned one fixture because the parser
  defaulted to quantity 1 and the lifecycle batch was capped.
* The same reply presented a six-day-old snapshot as current because a saved
  snapshot could never become a new refresh cycle and had no 24h horizon.
"""

import datetime as dt
import json

import pytest

import config
import fixture_merger
import lifecycle_storage as lstore
import live_lifecycle
import market_intelligence
import storage
import telegram_bot
import time_utils


def _iso(hours: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()


def _row(index: int, **overrides):
    record = {
        "lifecycle_id": f"football:espn_soccer:{9000 + index}",
        "sport": "football",
        "canonical_fixture_key": f"espn_soccer:{9000 + index}",
        "provider": "espn_soccer",
        "provider_fixture_id": str(9000 + index),
        "league_id": 39,
        "season": 2026,
        "home_team_id": f"home_{index}",
        "away_team_id": f"away_{index}",
        "kickoff_at": _iso(6 + index),
        "stage": "PREMATCH_SNAPSHOT_SAVED",
        "provider_status": "NS",
    }
    record.update(overrides)
    return lstore.upsert_lifecycle(record)


def _snapshot(row, snapshot_id=1, age_hours=0.5):
    created = _iso(-age_hours)
    return {
        "id": snapshot_id,
        "fixture_id": int(row["provider_fixture_id"]),
        "prediction_timestamp": created,
        "created_at": created,
        "kickoff_at": row["kickoff_at"],
        "prediction_context": "PRE_MATCH",
        "markets": {"match_result": {"home_win": 0.5, "draw": 0.25, "away_win": 0.25}},
        "confidence": {},
        "market_selection": {
            "status": "INSUFFICIENT_DATA",
            "confidence": "INSUFFICIENT_DATA",
            "reason": "insufficient_evidence",
        },
    }


# ---------------------------------------------------------------------------
# A. Quantity semantics
# ---------------------------------------------------------------------------


def test_all_games_request_is_unbounded_not_one():
    params = telegram_bot.parse_operation_parameters(
        "football", "Predict today football games"
    )
    assert params["quantity"] == telegram_bot.ALL_FIXTURES
    assert params["sport"] == "football"


def test_explicit_quantity_is_still_respected():
    assert (
        telegram_bot.parse_operation_parameters("football", "Predict top 5 games today")[
            "quantity"
        ]
        == 5
    )
    assert (
        telegram_bot.parse_operation_parameters("predict", "give me 3 games today")[
            "quantity"
        ]
        == 3
    )


def test_both_sports_are_kept_for_a_combined_request():
    params = telegram_bot.parse_operation_parameters(
        "predict", "Predict today's football and basketball games"
    )
    assert set(params["sports"]) == {"football", "basketball"}


def test_fixture_listing_without_a_quantity_is_unbounded():
    params = telegram_bot.parse_operation_parameters("fixtures", "Show today's fixtures")
    assert params["quantity"] == telegram_bot.ALL_FIXTURES


def test_unbounded_prediction_returns_every_eligible_fixture(monkeypatch):
    rows = [_row(index) for index in range(7)]
    monkeypatch.setattr(live_lifecycle, "discover", lambda *a, **k: {"discovered": 7, "tracked": 7})
    monkeypatch.setattr(live_lifecycle, "prematch", lambda *a, **k: {"eligible": 7})
    monkeypatch.setattr(live_lifecycle, "diagnostics", lambda *a, **k: {"on_date": 7})
    captured = {}

    def fake_list_tracked(*args, **kwargs):
        captured.update(kwargs)
        return rows

    monkeypatch.setattr(live_lifecycle, "list_tracked", fake_list_tracked)
    monkeypatch.setattr(
        telegram_bot,
        "_lifecycle_snapshot",
        lambda row: _snapshot(row, int(row["provider_fixture_id"]) - 8990),
    )
    results, _diagnostics = telegram_bot._lifecycle_predictions(
        "football", "2026-12-07", telegram_bot.ALL_FIXTURES, None
    )
    assert len(results) == 7
    # The read is explicitly unbounded; no hidden first page.
    assert captured["limit"] is None


def test_explicit_quantity_caps_the_result(monkeypatch):
    rows = [_row(index) for index in range(4)]
    monkeypatch.setattr(live_lifecycle, "discover", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "prematch", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: rows)
    monkeypatch.setattr(
        telegram_bot, "_lifecycle_snapshot", lambda row: _snapshot(row)
    )
    results, _ = telegram_bot._lifecycle_predictions("football", "2026-12-07", 2, None)
    assert len(results) == 2


# ---------------------------------------------------------------------------
# B. Telegram delivery
# ---------------------------------------------------------------------------


def test_long_reply_is_chunked_at_block_boundaries_without_loss():
    blocks = [f"Fixture: Team {index} vs Other {index}\n" + ("x" * 300) for index in range(30)]
    text = "\n\n---\n\n".join(blocks)
    chunks = telegram_bot.split_message_text(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= telegram_bot.TELEGRAM_CHUNK_CHARS for chunk in chunks)
    # No fixture block was split away from its separator.
    assert "\n\n---\n\n".join(chunks).replace("\n\n---\n\n", "") == text.replace(
        "\n\n---\n\n", ""
    )


def test_send_message_delivers_every_chunk(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram_bot, "TELEGRAM_TOKEN", "token")
    monkeypatch.setattr(telegram_bot, "CHAT_ID", "1")
    monkeypatch.setattr(
        telegram_bot, "_post_telegram", lambda payload: sent.append(payload["text"]) or {"ok": True}
    )
    telegram_bot.send_message("\n\n---\n\n".join(["a" * 3000, "b" * 3000]))
    assert len(sent) == 2
    assert sent[0].startswith("a")
    assert sent[1].startswith("b")


# ---------------------------------------------------------------------------
# C. Refresh lifecycle
# ---------------------------------------------------------------------------


def test_refresh_generation_is_stable_within_an_interval_and_moves_after():
    start = dt.datetime(2026, 12, 7, 10, 0, tzinfo=dt.timezone.utc)
    same = start + dt.timedelta(hours=1)
    later = start + dt.timedelta(hours=config.PREMATCH_REFRESH_INTERVAL_HOURS + 0.5)
    assert live_lifecycle._cycle_generation(start) == live_lifecycle._cycle_generation(same)
    assert live_lifecycle._cycle_generation(start) != live_lifecycle._cycle_generation(later)


def test_snapshot_key_changes_with_generation_but_not_kickoff_offset_format():
    key_one = live_lifecycle._snapshot_key(
        "football", 401875011, "PRE_MATCH", "2026-12-07T17:30Z", "g1"
    )
    key_two = live_lifecycle._snapshot_key(
        "football", 401875011, "PRE_MATCH", "2026-12-07T17:30:00+00:00", "g1"
    )
    key_three = live_lifecycle._snapshot_key(
        "football", 401875011, "PRE_MATCH", "2026-12-07T17:30Z", "g2"
    )
    assert key_one == key_two
    assert key_one != key_three


def test_old_saved_snapshot_is_due_for_refresh_but_current_one_is_not():
    row = {
        "sport": "football",
        "provider_fixture_id": "401875011",
        "kickoff_at": "2026-12-07T17:30:00+00:00",
        "prediction_cycle_key": "football:401875011:PRE_MATCH:2026-12-07T17:30:00+00:00",
    }
    assert live_lifecycle._refresh_due(row) is True
    row["prediction_cycle_key"] = live_lifecycle._prematch_cycle_key(row)
    assert live_lifecycle._refresh_due(row) is False


def test_cycle_claim_is_atomic_and_reusable(monkeypatch):
    row = _row(1, stage="PREMATCH_SNAPSHOT_SAVED")
    key = live_lifecycle._prematch_cycle_key(row)
    assert lstore.claim_prediction_cycle(row["lifecycle_id"], key) is True
    # The same generation was already claimed by another worker.
    assert lstore.claim_prediction_cycle(row["lifecycle_id"], key) is False
    assert lstore.claim_prediction_cycle(row["lifecycle_id"], key + ":g2") is True


def test_prematch_refreshes_only_after_the_generation_moves(monkeypatch):
    row = _row(2, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="stale-key")
    processed = []

    def fake_prematch(candidate):
        processed.append(candidate["lifecycle_id"])
        key = live_lifecycle._prematch_cycle_key(candidate)
        lstore.update_lifecycle(candidate["lifecycle_id"], prediction_cycle_key=key)
        return {**candidate, "prediction_cycle_key": key, "snapshot_id": 2}

    monkeypatch.setattr(live_lifecycle, "_prematch_football", fake_prematch)
    first = live_lifecycle.prematch(limit=None, sport="football", date_str=time_utils.local_today().isoformat())
    assert first["snapshots_saved"] == 1

    second = live_lifecycle.prematch(limit=None, sport="football", date_str=time_utils.local_today().isoformat())
    assert second["snapshots_saved"] == 0
    assert second["refresh_reused"] == 1
    assert processed == [row["lifecycle_id"]]


def test_later_generation_creates_a_new_snapshot_row():
    row = _row(3, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="stale-key")
    first_key = live_lifecycle._snapshot_key(
        "football", row["provider_fixture_id"], "PRE_MATCH", row["kickoff_at"], "g1"
    )
    second_key = live_lifecycle._snapshot_key(
        "football", row["provider_fixture_id"], "PRE_MATCH", row["kickoff_at"], "g2"
    )
    snapshot_one = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        home_team="Home",
        away_team="Away",
        markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        idempotency_key=first_key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 1.0}},
    )
    snapshot_two = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        home_team="Home",
        away_team="Away",
        markets={"match_result": {"home_win": 0.6, "draw": 0.2, "away_win": 0.2}},
        idempotency_key=second_key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 2.0}},
    )
    assert snapshot_one != snapshot_two
    assert storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        markets={},
        idempotency_key=first_key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 1.0}},
    ) == snapshot_one


def test_stale_and_refresh_failed_snapshots_are_not_current():
    now = dt.datetime(2026, 12, 7, 10, 0, tzinfo=dt.timezone.utc)
    old = {"prediction_timestamp": "2026-12-01T10:26:21+00:00"}
    freshness = telegram_bot._snapshot_freshness(old, now)
    assert freshness["fresh"] is False
    assert freshness["state"] == "STALE_SNAPSHOT"

    failed = telegram_bot._snapshot_freshness(
        {"prediction_timestamp": "2026-12-07T01:00:00+00:00"},
        now,
        {"error_state": "provider_error"},
    )
    assert failed["refresh_failed"] is True
    assert failed["fresh"] is False


def test_kickoff_passed_and_postponed_fixtures_never_receive_prematch():
    now = dt.datetime(2026, 12, 7, 18, 0, tzinfo=dt.timezone.utc)
    started = telegram_bot._fixture_lifecycle_state(
        {"stage": "TRACKED", "provider_status": "NS", "kickoff_at": "2026-12-07T17:30:00+00:00"},
        now,
    )
    postponed = telegram_bot._fixture_lifecycle_state(
        {"stage": "TRACKED", "provider_status": "PST", "kickoff_at": "2026-12-07T20:00:00+00:00"},
        now,
    )
    assert started in ("IN_PLAY", "UNKNOWN")
    assert postponed == "POSTPONED"


# ---------------------------------------------------------------------------
# D. Selector states
# ---------------------------------------------------------------------------


def test_missing_decision_timestamp_is_metadata_missing_not_abstention():
    decision = market_intelligence.select_best_market(
        "football",
        {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        fixture_id=1,
        evidence_cutoff=None,
    )
    assert decision["status"] == "METADATA_MISSING"
    text = telegram_bot.format_prediction_concise(
        {
            "home_team": "A",
            "away_team": "B",
            "markets": {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
            "market_selection": decision,
        }
    )
    assert "SELECTION NOT RECORDED" in text
    assert "NO STRONG MARKET" not in text


def test_unreadable_evidence_is_an_error_not_an_abstention(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(market_intelligence, "select_best_market", boom)
    prediction = {
        "home_team": "A",
        "away_team": "B",
        "markets": {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        "prediction_timestamp": "2026-12-07T10:00:00+00:00",
    }
    selection = market_intelligence.attach_market_selection(prediction, sport="football")
    assert selection["status"] == "EVIDENCE_ERROR"
    text = telegram_bot.format_prediction_concise(prediction)
    assert "EVIDENCE UNAVAILABLE" in text
    assert "NO STRONG MARKET" not in text


def test_genuine_abstention_still_reports_no_strong_market():
    decision = {
        "status": "NO_STRONG_MARKET",
        "confidence": "NO_STRONG_MARKET",
        "reason": "no_market_meets_evidence_gate",
        "abstention_detail": {"evidence_lift_below_threshold": 4},
    }
    text = telegram_bot.format_prediction_concise(
        {
            "home_team": "A",
            "away_team": "B",
            "markets": {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
            "market_selection": decision,
        }
    )
    assert "NO STRONG MARKET" in text
    assert "evidence_lift_below_threshold=4" in text


# ---------------------------------------------------------------------------
# G. Provider date conversion
# ---------------------------------------------------------------------------


def test_lagos_local_day_requests_both_touching_utc_provider_dates():
    assert live_lifecycle.provider_dates_for_local_day("2026-12-07") == [
        "2026-12-06",
        "2026-12-07",
    ]
    # A fixture at 23:30 UTC belongs to the next local day and is still fetched.
    assert time_utils.in_local_day("2026-12-07T23:30:00Z", "2026-12-08")
    assert live_lifecycle.provider_dates_for_local_day("2026-12-08") == [
        "2026-12-07",
        "2026-12-08",
    ]


def test_multi_date_discovery_deduplicates_the_same_provider_fixture(monkeypatch):
    fixture = {
        "fixture": {"id": 401875011, "date": "2026-12-07T17:30Z", "status": {"short": "NS"}},
        "league": {"id": 135, "season": 2026},
        "teams": {"home": {"id": 1, "name": "Venezia"}, "away": {"id": 2, "name": "Sassuolo"}},
        "provider_provenance": {"provider": "espn_soccer", "parser_version": "t"},
    }
    calls = []

    def loader(day, league_ids=None):
        calls.append(day)
        return [fixture]

    monkeypatch.setattr(fixture_merger.provider_registry, "supports", lambda *a, **k: True)
    monkeypatch.setattr(fixture_merger.provider_health, "allows_request", lambda *a, **k: True)
    monkeypatch.setattr(
        fixture_merger.provider_health,
        "call_with_retry",
        lambda provider, fn, **kwargs: (fn(), {"attempts": 1}),
    )
    outcome = fixture_merger.discover(
        "football",
        "2026-12-07",
        [135],
        adapters={"espn_soccer": loader},
        dates=["2026-12-06", "2026-12-07"],
    )
    assert sorted(calls) == ["2026-12-06", "2026-12-07"]
    assert len(outcome["fixtures"]) == 1
    assert outcome["provider_counts"]["espn_soccer"] == 1


@pytest.mark.parametrize(
    "workflow",
    ["telegram_webhook", "autonomous", "daily", "historical", "backtest"],
)
def test_every_python_workflow_pins_the_prediction_timezone(workflow):
    with open(f".github/workflows/{workflow}.yml", encoding="utf-8") as handle:
        assert "PREDICTION_TIMEZONE: Africa/Lagos" in handle.read()


def test_boltzmann_style_json_round_trip_of_all_quantity_is_explicit():
    params = telegram_bot.parse_operation_parameters("football", "Predict today football games")
    restored = json.loads(json.dumps(params))
    assert restored["quantity"] == "ALL"
