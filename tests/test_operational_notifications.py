"""Durable operational events and the Telegram notification outbox."""

import lifecycle_storage
import operational_notifications
import storage


def _reset():
    operational_notifications.__dict__.setdefault("_", None)


def test_publish_event_is_durable_and_deduped():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    first = operational_notifications.publish_event(
        "fixture_discovery_completed",
        operation="discover",
        status="success",
        sport="football",
        detail={"fixtures_processed": 24},
        dedupe_key="discover-2026-12-06",
    )
    second = operational_notifications.publish_event(
        "fixture_discovery_completed",
        operation="discover",
        status="success",
        sport="football",
        detail={"fixtures_processed": 24},
        dedupe_key="discover-2026-12-06",
    )
    assert first["recorded"] is True
    assert second["recorded"] is True
    events = lifecycle_storage.get_events(event_type="fixture_discovery_completed", limit=10)
    assert len(events) == 1
    assert events[0]["detail"]["fixtures_processed"] == 24


def test_successful_delivery_is_only_recorded_after_transport_ok():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    queued = operational_notifications.enqueue(
        "TEST complete", dedupe_key="op:success", operation="op", task_status="success"
    )
    assert queued["queued"] is True

    sent = []

    def transport(text):
        sent.append(text)
        return {"ok": True, "result": {"message_id": 4242}}

    result = operational_notifications.dispatch(limit=10, transport=transport)
    assert result["attempted"] == 1
    assert result["delivered"] == 1
    assert sent == ["TEST complete"]

    report = operational_notifications.status()
    assert report["counts"].get("delivered") == 1
    assert report["last_delivered"]["telegram_message_id"] == 4242

    # An injected transport is a controlled test. It must never be recorded in
    # a way that reads as a real Telegram receipt.
    delivered = lifecycle_storage.get_events(event_type="notification_delivered", limit=10)
    assert delivered[0]["detail"]["transport"] == "injected_test"
    assert delivered[0]["detail"]["verified_receipt"] is False


def test_failed_delivery_schedules_retry_and_keeps_task_status():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    operational_notifications.enqueue(
        "TEST retry", dedupe_key="op:retry", operation="op", task_status="success"
    )

    def transport(text):
        raise RuntimeError("telegram down")

    result = operational_notifications.dispatch(limit=10, transport=transport)
    assert result["attempted"] == 1
    assert result["delivered"] == 0
    assert result["failed"] == 1

    report = operational_notifications.status()
    assert report["counts"].get("retrying") == 1
    pending = report["undelivered"][0]
    assert pending["attempts"] == 1
    # The task status is untouched by a delivery problem.
    assert pending["task_status"] == "success"
    assert "telegram down" in str(pending["last_error"])

    # Nothing is due until the backoff expires.
    assert operational_notifications.dispatch(limit=10, transport=transport)["due"] == 0


def test_retry_eventually_delivers_and_attempt_history_is_kept():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    operational_notifications.enqueue(
        "TEST recovery", dedupe_key="op:recovery", operation="op", task_status="success"
    )
    operational_notifications.dispatch(
        limit=10, transport=lambda text: {"ok": False, "description": "429 rate limited"}
    )
    states = operational_notifications._fold_states()
    state = next(iter(states.values()))
    future = state["next_attempt_at"]
    operational_notifications.dispatch(
        limit=10,
        transport=lambda text: {"ok": True, "result": {"message_id": 7}},
        now=future,
    )
    final = operational_notifications.status()["last_delivered"]
    assert final["state"] == "delivered"
    assert [entry["outcome"] for entry in final["attempt_log"]] == ["failed", "delivered"]


def test_exhausted_attempts_are_abandoned_not_reported_delivered():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    operational_notifications.enqueue(
        "TEST abandon", dedupe_key="op:abandon", operation="op", max_attempts=1
    )
    result = operational_notifications.dispatch(
        limit=10, transport=lambda text: {"ok": False, "description": "403 forbidden"}
    )
    assert result["delivered"] == 0
    report = operational_notifications.status()
    assert report["counts"].get("abandoned") == 1
    assert report["last_delivered"] is None


def test_notify_operation_records_start_and_completion_messages():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    operational_notifications.notify_operation(
        "autonomous:prematch",
        "started",
        {"started_at": "2026-12-06T10:00:00+00:00"},
        dedupe_key="prematch:1",
    )
    operational_notifications.notify_operation(
        "autonomous:prematch",
        "success",
        {
            "started_at": "2026-12-06T10:00:00+00:00",
            "finished_at": "2026-12-06T10:01:30+00:00",
            "duration_seconds": 90.0,
            "snapshots_created": 3,
            "fixtures_processed": 8,
            "model_version": "v3.0.0",
        },
        dedupe_key="prematch:1",
    )
    states = operational_notifications._fold_states()
    texts = {state["text"] for state in states.values()}
    assert any("STARTED" in text for text in texts)
    completion = [text for text in texts if "COMPLETE" in text][0]
    assert "Snapshots created: 3" in completion
    assert "Fixtures processed: 8" in completion
    assert "Model: v3.0.0" in completion
    assert "Duration: 90.0s" in completion


def test_unreported_counts_are_omitted_not_zeroed():
    message = operational_notifications.format_operation_message(
        "autonomous:live", "success", {"duration_seconds": 1.5}
    )
    assert "Predictions created" not in message
    assert "Snapshots created" not in message


def test_health_report_distinguishes_task_and_delivery_state():
    storage.init_db()
    lifecycle_storage.ensure_schema()
    report = operational_notifications.health_report()
    assert "database" in report
    assert report["database"]["state"] == "ok"
    assert "scheduler" in report
    assert report["scheduler"]["state"] in ("enabled", "disabled", "unknown")
    assert "notifications" in report
    assert "providers" in report


def test_command_center_ops_answer_without_telegram_credentials():
    import telegram_bot

    storage.init_db()
    lifecycle_storage.ensure_schema()
    operational_notifications.notify_operation(
        "autonomous:discover",
        "success",
        {"fixtures_processed": 4},
        dedupe_key="discover:cc",
    )
    events_text = telegram_bot.handle_events_op()
    assert "OPERATIONAL EVENTS" in events_text
    assert "autonomous:discover" in events_text

    notifications_text = telegram_bot.handle_notifications_op()
    assert "NOTIFICATION DELIVERY" in notifications_text
    assert "Undelivered:" in notifications_text
    if not telegram_bot.TELEGRAM_TOKEN:
        assert "not configured" in notifications_text

    jobs_text = telegram_bot.handle_jobs_op()
    assert "JOB & SCHEDULER STATUS" in jobs_text
    assert "Scheduler:" in jobs_text


def test_operations_are_routable():
    import telegram_bot

    assert telegram_bot.resolve_operation("/events")[0] == "events"
    assert telegram_bot.resolve_operation("/notifications")[0] == "notifications"
    assert telegram_bot.resolve_operation("/jobs")[0] == "jobs"
    assert telegram_bot.resolve_operation("show recent events")[0] == "events"
    assert telegram_bot.resolve_operation("what is undelivered")[0] == "notifications"
    assert telegram_bot.resolve_operation("scheduler status")[0] == "jobs"
