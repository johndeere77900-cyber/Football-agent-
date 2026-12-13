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


def _day_and_kickoff(hours_ahead: int = 2):
    """A Lagos local day plus a future kickoff that stays inside that same day.

    The previous helper added hours to *now*, so a test that ran after 23:00
    local time placed its fixture on the next local day and the date-scoped
    pre-match queue correctly excluded it. Pinning both values removes that
    wall-clock dependency.
    """
    now = dt.datetime.now(dt.timezone.utc)
    day = time_utils.local_today(now)
    start, end = time_utils.local_date_bounds_utc(day.isoformat())
    if now + dt.timedelta(hours=hours_ahead) >= end:
        day = day + dt.timedelta(days=1)
        start, end = time_utils.local_date_bounds_utc(day.isoformat())
    kickoff = max(now + dt.timedelta(hours=hours_ahead), start + dt.timedelta(hours=1))
    if kickoff >= end:
        kickoff = start + dt.timedelta(hours=1)
    return day.isoformat(), kickoff.isoformat()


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
    assert len(results) == 4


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
    day, kickoff = _day_and_kickoff()
    row = _row(
        2,
        stage="PREMATCH_SNAPSHOT_SAVED",
        prediction_cycle_key="stale-key",
        kickoff_at=kickoff,
    )
    processed = []

    def fake_prematch(candidate):
        processed.append(candidate["lifecycle_id"])
        key = live_lifecycle._prematch_cycle_key(candidate)
        snapshot_id = storage.save_prediction_snapshot(
            fixture_id=int(candidate["provider_fixture_id"]),
            sport="football",
            kickoff_at=candidate["kickoff_at"],
            home_team="Home",
            away_team="Away",
            markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
            idempotency_key=key,
            lifecycle_id=candidate["lifecycle_id"],
            model_inputs={"features": {"elo_diff": 1.0}},
        )
        lstore.update_lifecycle(candidate["lifecycle_id"], prediction_cycle_key=key)
        return {**candidate, "prediction_cycle_key": key, "snapshot_id": snapshot_id}

    monkeypatch.setattr(live_lifecycle, "_prematch_football", fake_prematch)
    first = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert first["snapshots_saved"] == 1

    second = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert second["snapshots_saved"] == 0
    assert second["refresh_reused"] == 1
    assert processed == [row["lifecycle_id"]]


def test_claim_without_a_snapshot_is_recovered_in_the_same_generation(monkeypatch):
    """A crash between the claim and the insert must not lose the generation."""
    day, kickoff = _day_and_kickoff()
    row = _row(8, stage="PREMATCH_SNAPSHOT_SAVED", kickoff_at=kickoff)
    key = live_lifecycle._prematch_cycle_key(row)
    # Worker A claimed this generation and died before the snapshot insert.
    lstore.update_lifecycle(row["lifecycle_id"], prediction_cycle_key=key)
    assert storage.prediction_snapshot_id_for_key(key) is None

    def fake_prematch(candidate):
        snapshot_id = storage.save_prediction_snapshot(
            fixture_id=int(candidate["provider_fixture_id"]),
            sport="football",
            kickoff_at=candidate["kickoff_at"],
            home_team="Home",
            away_team="Away",
            markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
            idempotency_key=key,
            lifecycle_id=candidate["lifecycle_id"],
            model_inputs={"features": {"elo_diff": 1.0}},
        )
        return {**candidate, "snapshot_id": snapshot_id}

    monkeypatch.setattr(live_lifecycle, "_prematch_football", fake_prematch)
    recovered = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert recovered["refresh_recovered"] == 1
    assert recovered["snapshots_saved"] == 1
    assert storage.prediction_snapshot_id_for_key(key) is not None

    # The next request in the same generation reuses the recovered snapshot.
    reused = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert reused["snapshots_saved"] == 0
    assert reused["refresh_reused"] == 1
    assert reused["refresh_recovered"] == 0


def test_lifecycle_pagination_reads_every_page(monkeypatch):
    """An ALL request must not stop at the first page of tracked rows.

    The unbounded read asks SQL for 1 000-row pages, so the boundary is crossed
    with 1 001 real rows: the first page alone would silently hide the last one.
    """
    day, kickoff = _day_and_kickoff()
    rows = [_row(1000 + index, kickoff_at=kickoff) for index in range(1001)]
    expected = {row["lifecycle_id"] for row in rows}
    offsets = []
    original = lstore.list_lifecycles

    def counting_list_lifecycles(*args, **kwargs):
        offsets.append(kwargs.get("offset", 0))
        return original(*args, **kwargs)

    monkeypatch.setattr(lstore, "list_lifecycles", counting_list_lifecycles)
    tracked = live_lifecycle.list_tracked("football", date_str=day, limit=None)
    assert {row["lifecycle_id"] for row in tracked} == expected
    assert len(tracked) == 1001
    assert len(offsets) >= 2, offsets


def test_changed_kickoff_snapshot_is_not_attached(monkeypatch):
    """A rescheduled fixture instance never borrows the old kickoff's snapshot."""
    row = _row(30, kickoff_at="2026-12-20T18:00:00+00:00")
    monkeypatch.setattr(
        storage,
        "get_prediction_snapshots",
        lambda **kwargs: [
            {
                "id": 5,
                "fixture_id": int(row["provider_fixture_id"]),
                "prediction_context": "PRE_MATCH",
                "kickoff_at": "2026-12-19T18:00:00+00:00",
                "prediction_timestamp": _iso(-1),
                "markets": {},
            }
        ],
    )
    assert telegram_bot._lifecycle_snapshot(row) is None


def test_structured_envelope_without_text_keeps_all_fixtures(monkeypatch):
    """A gateway envelope with an operation and no text is still an ALL request."""
    captured = {}

    def fake_predict(params):
        captured.update(params)
        return "ok"

    monkeypatch.setattr(telegram_bot, "handle_predict_op", fake_predict)
    monkeypatch.setattr(telegram_bot, "CHAT_ID", None)
    monkeypatch.setattr(telegram_bot.storage, "save_operation_request", lambda **kwargs: None)
    monkeypatch.setattr(telegram_bot, "append_memory", lambda *args, **kwargs: None)
    envelope = json.dumps(
        {"version": "1.0", "request_id": "req_env_all", "operation": "predict"}
    )
    result = telegram_bot.process_telegram_update(envelope)
    assert result == "ok"
    assert captured["quantity"] == telegram_bot.ALL_FIXTURES
    assert captured["sport"] == "football"
    # The envelope JSON itself is never treated as the user's message.
    assert "{" not in str(captured.get("raw_text") or "")


# ---------------------------------------------------------------------------
# E. PostgreSQL claim and snapshot concurrency
# ---------------------------------------------------------------------------


def test_two_postgres_workers_cannot_both_claim_one_generation(disposable_postgres):
    """Two real connections: exactly one of them changes the stored cycle key."""
    import threading

    row = _row(40, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="previous-gen")
    key = live_lifecycle._prematch_cycle_key(row)
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=10)
            results.append(lstore.claim_prediction_cycle(row["lifecycle_id"], key))
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(results) == [False, True], results
    assert lstore.get_lifecycle(row["lifecycle_id"])["prediction_cycle_key"] == key


def test_two_postgres_workers_persist_one_snapshot_per_generation(disposable_postgres):
    """Both workers may run, but the generation keeps exactly one snapshot."""
    import threading

    row = _row(41, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="previous-gen")
    key = live_lifecycle._prematch_cycle_key(row)
    snapshot_ids = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=10)
            fresh = lstore.get_lifecycle(row["lifecycle_id"])
            _fresh, owned = live_lifecycle._claim_cycle(fresh, key)
            if not owned:
                return
            snapshot_ids.append(
                storage.save_prediction_snapshot(
                    fixture_id=int(row["provider_fixture_id"]),
                    sport="football",
                    kickoff_at=row["kickoff_at"],
                    home_team="Home",
                    away_team="Away",
                    markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
                    idempotency_key=key,
                    lifecycle_id=row["lifecycle_id"],
                    model_inputs={"features": {"elo_diff": 1.0}},
                )
            )
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert snapshot_ids, "no worker persisted the generation"
    assert len(set(snapshot_ids)) == 1, snapshot_ids
    conn, backend = storage._connect()
    try:
        assert backend == "postgres"
        count = conn.execute(
            "SELECT count(*) FROM prediction_snapshots WHERE idempotency_key = %s", (key,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_postgres_claim_retry_after_a_crash_is_recoverable(disposable_postgres):
    """The claim survives, the snapshot does not, and a retry still recovers."""
    row = _row(42, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="previous-gen")
    key = live_lifecycle._prematch_cycle_key(row)
    assert lstore.claim_prediction_cycle(row["lifecycle_id"], key) is True
    assert storage.prediction_snapshot_id_for_key(key) is None

    fresh = lstore.get_lifecycle(row["lifecycle_id"])
    _fresh, owned = live_lifecycle._claim_cycle(fresh, key)
    assert owned is True, "a crash between claim and insert blocked recovery"
    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        home_team="Home",
        away_team="Away",
        markets={},
        idempotency_key=key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {}},
    )
    assert storage.prediction_snapshot_id_for_key(key) == snapshot_id

    # Once persisted, the same generation is reused and never regenerated.
    fresh = lstore.get_lifecycle(row["lifecycle_id"])
    _fresh, owned_again = live_lifecycle._claim_cycle(fresh, key)
    assert owned_again is False


def test_postgres_new_generation_creates_one_more_immutable_snapshot(disposable_postgres):
    row = _row(43, stage="PREMATCH_SNAPSHOT_SAVED", prediction_cycle_key="previous-gen")
    older = live_lifecycle._snapshot_key(
        "football", row["provider_fixture_id"], "PRE_MATCH", row["kickoff_at"], "g1"
    )
    newer = live_lifecycle._snapshot_key(
        "football", row["provider_fixture_id"], "PRE_MATCH", row["kickoff_at"], "g2"
    )
    first = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        home_team="Home",
        away_team="Away",
        markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        idempotency_key=older,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 1.0}},
    )
    second = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        sport="football",
        kickoff_at=row["kickoff_at"],
        home_team="Home",
        away_team="Away",
        markets={"match_result": {"home_win": 0.6, "draw": 0.2, "away_win": 0.2}},
        idempotency_key=newer,
        lifecycle_id=row["lifecycle_id"],
        model_inputs={"features": {"elo_diff": 2.0}},
    )
    assert first != second
    assert storage.prediction_snapshot_id_for_key(older) == first
    assert storage.prediction_snapshot_id_for_key(newer) == second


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


# ---------------------------------------------------------------------------
# H. Fixture-level omission reasons
# ---------------------------------------------------------------------------

def _diagnostics_for(monkeypatch, rows, snapshot_lookup, prematch=None):
    monkeypatch.setattr(live_lifecycle, "discover", lambda *a, **k: {})
    monkeypatch.setattr(
        live_lifecycle, "prematch", lambda *a, **k: prematch if prematch is not None else {}
    )
    monkeypatch.setattr(live_lifecycle, "diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(live_lifecycle, "list_tracked", lambda *a, **k: rows)
    monkeypatch.setattr(telegram_bot, "_lifecycle_snapshot", snapshot_lookup)
    return telegram_bot._lifecycle_predictions(
        "football", "2026-12-07", telegram_bot.ALL_FIXTURES, None
    )


def _omission_for(diagnostics, reason_code):
    matches = [
        item
        for item in diagnostics.get("omission_reasons") or []
        if item.get("reason_code") == reason_code
    ]
    assert matches, diagnostics.get("omission_reasons")
    return matches[0]


def test_provider_failure_is_not_reduced_to_missing_snapshot(monkeypatch):
    row = _row(20)
    lstore.update_lifecycle(
        row["lifecycle_id"],
        error_class="provider_error",
        error_state="timeout fetching prematch payload",
    )
    row = lstore.get_lifecycle(row["lifecycle_id"])
    _results, diagnostics = _diagnostics_for(monkeypatch, [row], lambda candidate: None)

    record = _omission_for(diagnostics, "PROVIDER_FAILURE")
    assert "timeout fetching prematch payload" in record["detail"]
    assert record["fixture_id"] == row["provider_fixture_id"]
    assert record["lifecycle_id"] == row["lifecycle_id"]
    assert record["home"] and record["away"]
    assert record["eligible_for_prematch"] is True
    assert record["evaluation_attempted"] is True


def test_prematch_reason_is_preserved_for_a_fixture_without_a_snapshot(monkeypatch):
    row = _row(21)
    prematch = {
        "eligible": 1,
        "eligible_population_complete": True,
        "prediction_coverage_complete": False,
        "outcomes": [
            {
                "sport": "football",
                "fixture_id": row["provider_fixture_id"],
                "lifecycle_id": row["lifecycle_id"],
                "reason_code": "QUOTA_EXHAUSTED",
                "detail": "daily provider quota reached",
                "eligible_for_prematch": True,
                "evaluation_attempted": True,
            }
        ],
    }
    _results, diagnostics = _diagnostics_for(
        monkeypatch, [row], lambda candidate: None, prematch=prematch
    )
    record = _omission_for(diagnostics, "QUOTA_EXHAUSTED")
    assert "daily provider quota reached" in record["detail"]
    assert diagnostics["coverage_complete"] is False


def test_stale_snapshot_retains_its_own_reason(monkeypatch):
    row = _row(22)
    _results, diagnostics = _diagnostics_for(
        monkeypatch, [row], lambda candidate: _snapshot(candidate, age_hours=48)
    )
    record = _omission_for(diagnostics, "STALE_SNAPSHOT")
    assert "48.0" in record["detail"] or "48" in record["detail"]
    assert record["evaluation_attempted"] is True


def test_model_not_ready_and_retry_states_keep_their_reason(monkeypatch):
    model_row = _row(23)
    lstore.update_lifecycle(
        model_row["lifecycle_id"], error_class="model_error", error_state="insufficient features"
    )
    model_row = lstore.get_lifecycle(model_row["lifecycle_id"])

    exhausted_row = _row(24)
    lstore.update_lifecycle(
        exhausted_row["lifecycle_id"],
        retry_count=live_lifecycle.MAX_PREMATCH_RETRIES,
        error_class="provider_error",
        error_state="provider timed out",
    )
    exhausted_row = lstore.get_lifecycle(exhausted_row["lifecycle_id"])

    _results, diagnostics = _diagnostics_for(
        monkeypatch, [model_row, exhausted_row], lambda candidate: None
    )
    assert _omission_for(diagnostics, "MODEL_NOT_READY")["fixture_id"] == model_row["provider_fixture_id"]
    assert _omission_for(diagnostics, "RETRY_EXHAUSTED")["fixture_id"] == exhausted_row["provider_fixture_id"]


def test_selector_abstentions_preserve_the_real_reason(monkeypatch):
    row = _row(25)

    def snapshot(candidate):
        payload = _snapshot(candidate)
        payload["market_selection"] = {
            "status": "NO_STRONG_MARKET",
            "confidence": "NO_STRONG_MARKET",
            "reason": "no_market_meets_evidence_gate",
        }
        return payload

    results, diagnostics = _diagnostics_for(monkeypatch, [row], snapshot)
    assert len(results) == 1
    abstention = diagnostics["selection_abstentions"][0]
    assert abstention["reason_code"] == "NO_QUALIFYING_MARKET"
    assert abstention["detail"] == "no_market_meets_evidence_gate"
    assert diagnostics["counts"]["selector_abstained"] == 1


def test_insufficient_evidence_abstention_is_reported(monkeypatch):
    row = _row(26)
    _results, diagnostics = _diagnostics_for(
        monkeypatch, [row], lambda candidate: _snapshot(candidate)
    )
    abstention = diagnostics["selection_abstentions"][0]
    assert abstention["reason_code"] == "INSUFFICIENT_EVIDENCE"


def test_duplicate_rows_do_not_duplicate_omission_entries(monkeypatch):
    row = _row(27)
    lstore.update_lifecycle(row["lifecycle_id"], error_class="provider_error", error_state="boom")
    row = lstore.get_lifecycle(row["lifecycle_id"])
    _results, diagnostics = _diagnostics_for(monkeypatch, [row, row], lambda candidate: None)
    provider_records = [
        item
        for item in diagnostics["omission_reasons"]
        if item["reason_code"] == "PROVIDER_FAILURE"
    ]
    assert len(provider_records) == 1
    assert diagnostics["counts"]["omitted"] == 1


def test_population_and_coverage_flags_are_separate(monkeypatch):
    row = _row(28)
    prematch = {
        "eligible": 1,
        "eligible_population_complete": True,
        "prediction_coverage_complete": False,
    }
    _results, diagnostics = _diagnostics_for(
        monkeypatch, [row], lambda candidate: _snapshot(candidate), prematch=prematch
    )
    assert diagnostics["eligible_population_complete"] is True
    assert diagnostics["population_complete"] is True
    assert diagnostics["prediction_coverage_complete"] is False
    assert diagnostics["coverage_complete"] is False


def test_more_than_two_hundred_eligible_fixtures_are_all_evaluated(monkeypatch):
    day, kickoff = _day_and_kickoff()
    [_row(2000 + index, kickoff_at=kickoff) for index in range(1100)]
    monkeypatch.setattr(
        live_lifecycle,
        "_prematch_football",
        lambda candidate: {**candidate, "stage": "PREMATCH_SNAPSHOT_SAVED"},
    )
    result = live_lifecycle.prematch(limit=None, sport="football", date_str=day)
    assert result["evaluated"] == 1100
    assert result["scanned_pages"] >= 2
    assert result["window_exhausted"] is True
    assert result["eligible_population_complete"] is True
    assert result["prediction_coverage_complete"] is True


def test_safety_cap_is_reported_as_a_truncated_incomplete_population(monkeypatch):
    rows = [
        {
            "sport": "football",
            "provider": "espn_soccer",
            "provider_fixture_id": str(30000 + index),
            "lifecycle_id": f"football:espn_soccer:{30000 + index}",
            "kickoff_at": _iso(6),
            "stage": "TRACKED",
            "provider_status": "NS",
            "league_id": 39,
            "home_team_id": f"home_{index}",
            "away_team_id": f"away_{index}",
        }
        for index in range(20000)
    ]
    prematch = {"eligible_population_complete": True, "prediction_coverage_complete": True}
    results, diagnostics = _diagnostics_for(
        monkeypatch, rows, lambda candidate: None, prematch=prematch
    )
    assert results == []
    assert diagnostics["tracked_population_truncated"] is True
    assert diagnostics["tracked_population_complete"] is False
    assert diagnostics["tracked_safety_cap"] == 20000
    assert diagnostics["coverage_complete"] is False
    assert diagnostics["counts"]["omitted"] == 20000


def test_untracked_upcoming_fixture_without_snapshot_keeps_coverage_incomplete(monkeypatch):
    row = _row(29)
    _results, diagnostics = _diagnostics_for(monkeypatch, [row], lambda candidate: None)
    assert diagnostics["counts"]["no_snapshot"] == 1
    assert diagnostics["coverage_complete"] is False
    record = _omission_for(diagnostics, "MISSING_SNAPSHOT")
    assert record["evaluation_attempted"] is False
