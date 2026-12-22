"""
Durable operational events and Telegram notification outbox.

The agent must be able to tell the Command Center what it did without waiting
for a user to send a message. This module is that channel:

    workflow stage
      -> structured operational event          (operational_events view)
      -> durable outbox row                    (notification_queued event)
      -> dispatcher with bounded backoff       (notification_dispatched / _failed)
      -> Telegram Bot API
      -> confirmed delivery                    (notification_delivered)

Storage is the existing, already-authorized ``lifecycle_events`` table. The
repository never executes PostgreSQL DDL, and an append-only event log is a
better fit than a mutable outbox row anyway: every state change is a durable
event with an ``event_key``, so dedupe, attempt history and delivery status are
reconstructible and auditable, and a crash mid-dispatch leaves the queue intact.

Three ideas are kept strictly separate, because conflating them is how an
operator ends up trusting a notification that was never sent:

* **task status** -- did the workflow stage succeed?
* **delivery status** -- did Telegram confirm this message?
* **notification failure** -- a delivery problem never fails prediction,
  grading or learning.

Nothing is ever reported as delivered without a Telegram ``ok`` response.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

import config
import lifecycle_storage

logger = logging.getLogger(__name__)

QUEUED = "notification_queued"
DELIVERED = "notification_delivered"
FAILED = "notification_failed"
RETRY_SCHEDULED = "notification_retry_scheduled"
ABANDONED = "notification_abandoned"
HELD = "notification_held"
SUPPRESSED = "notification_suppressed"

# The autonomous workflow runs every few minutes. Its STARTED / COMPLETE /
# FAILED messages reached the owner as a steady stream of operational noise.
# They are suppressed by default, but the durable operation events behind them
# are still recorded, so the run log and the failure record stay complete.
AUTONOMOUS_OPERATION_PREFIXES = ("autonomous:",)
AUTONOMOUS_NOTIFICATION_ENV = "AUTONOMOUS_TELEGRAM_OPERATIONAL_NOTIFICATIONS"
SUPPRESSION_REASON = "autonomous_operational_telegram_suppressed"

TASK_STARTED = "operation_started"
TASK_COMPLETED = "operation_completed"
TASK_FAILED = "operation_failed"
TASK_RECOVERED = "operation_recovered"

# Journey-level signals the Command Center must surface.
SIGNAL_TYPES = (
    "fixture_discovery_completed",
    "prematch_predictions_completed",
    "live_monitoring_started",
    "live_monitoring_completed",
    "results_verified",
    "grading_completed",
    "training_started",
    "training_completed",
    "candidate_created",
    "candidate_rejected",
    "provider_unavailable",
    "database_failure",
    "identity_unresolved",
    "quality_gate_blocked",
)

MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 1800


def autonomous_telegram_notifications_enabled() -> bool:
    """Whether autonomous operational messages may reach Telegram.

    Off unless explicitly turned on. Prediction messages never pass through
    this switch: they are sent by ``telegram_bot`` directly.
    """
    value = os.environ.get(AUTONOMOUS_NOTIFICATION_ENV)
    if value is None:
        value = getattr(config, "AUTONOMOUS_TELEGRAM_OPERATIONAL_NOTIFICATIONS", False)
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def telegram_notifications_allowed(operation: str) -> bool:
    """Whether this operation may queue an owner-facing Telegram message."""
    name = str(operation or "")
    if any(name.startswith(prefix) for prefix in AUTONOMOUS_OPERATION_PREFIXES):
        return autonomous_telegram_notifications_enabled()
    return True


def notification_id_for(operation: str, dedupe_key: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"football-agent:{operation}:{dedupe_key}").hex


def suppress_notification(
    notification_id: str,
    *,
    operation: str = "",
    reason: str = SUPPRESSION_REASON,
) -> Dict[str, Any]:
    """Record that a queued operational message will never be delivered.

    The event is durable, so a suppressed message is auditable rather than
    simply missing.
    """
    try:
        lifecycle_storage.record_event(
            SUPPRESSED,
            correlation_id=notification_id,
            stage=operation or None,
            outcome="suppressed",
            detail={"notification_id": notification_id, "reason": reason},
            event_key=f"{SUPPRESSED}|{notification_id}",
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not record suppressed notification %s: %s", notification_id, exc)
    return {"notification_id": notification_id, "state": "suppressed", "reason": reason}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(value: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _detail(value) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ---------------------------------------------------------------------------
# event recording
# ---------------------------------------------------------------------------

def publish_event(
    event_type: str,
    *,
    operation: str = "",
    status: str = "",
    sport: Optional[str] = None,
    competition: Optional[str] = None,
    lifecycle_id: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    dedupe_key: Optional[str] = None,
    occurred_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Record one structured operational event. Never raises.

    Returns the recorded event, or ``{"recorded": False, "error": ...}`` when
    the event store is unavailable. A monitoring problem must not stop the work
    that produced the event.
    """
    payload = dict(detail or {})
    payload.setdefault("operation", operation)
    payload.setdefault("status", status)
    if competition:
        payload.setdefault("competition", competition)
    stamp = occurred_at or _now()
    key = f"{event_type}|{dedupe_key}" if dedupe_key else f"{event_type}|{uuid.uuid4().hex}"
    try:
        event = lifecycle_storage.record_event(
            event_type,
            sport=sport,
            lifecycle_id=lifecycle_id,
            correlation_id=operation or lifecycle_id,
            stage=operation or None,
            outcome=status or None,
            detail=payload,
            occurred_at=stamp,
            event_key=key,
        )
        return {"recorded": True, "event_key": key, **event}
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Operational event %s could not be recorded: %s", event_type, exc)
        return {"recorded": False, "event_key": key, "error": str(exc), "event_type": event_type}


def format_operation_message(
    operation: str,
    status: str,
    detail: Optional[Dict[str, Any]] = None,
    *,
    sport: Optional[str] = None,
) -> str:
    """Render the owner-facing summary for a completed or failed operation.

    Only fields the stage actually produced are printed. A missing count is
    omitted rather than shown as zero, so an unreported number can never be
    mistaken for a measured one.
    """
    payload = dict(detail or {})
    label = {
        "started": "STARTED",
        "success": "COMPLETE",
        "partial": "PARTIAL",
        "failed": "FAILED",
    }.get(status, str(status or "UPDATE").upper())
    lines = [f"*{label}* `{operation}`"]
    if sport:
        lines[0] += f" · {sport}"
    competition = payload.get("competition")
    if competition:
        lines.append(f"Competition: {competition}")
    summary = payload.get("summary")
    if summary:
        lines.append(str(summary)[:400])

    for key, caption in (
        ("started_at", "Started"),
        ("finished_at", "Finished"),
        ("duration_seconds", "Duration"),
    ):
        value = payload.get(key)
        if value in (None, ""):
            continue
        if key == "duration_seconds":
            try:
                lines.append(f"{caption}: {float(value):.1f}s")
            except (TypeError, ValueError):
                lines.append(f"{caption}: {value}")
        else:
            lines.append(f"{caption}: {value}")

    counts = (
        ("fixtures_processed", "Fixtures processed"),
        ("records_processed", "Records processed"),
        ("succeeded", "Succeeded"),
        ("failed", "Failed"),
        ("predictions_created", "Predictions created"),
        ("snapshots_created", "Snapshots created"),
        ("results_verified", "Results verified"),
        ("predictions_graded", "Predictions graded"),
        ("training_rows", "Training rows"),
    )
    for key, caption in counts:
        value = payload.get(key)
        if value in (None, ""):
            continue
        lines.append(f"{caption}: {value}")

    model_version = payload.get("model_version")
    if model_version:
        lines.append(f"Model: {model_version}")

    error = payload.get("error")
    if error:
        lines.append(f"Error: {str(error)[:400]}")
    action = payload.get("owner_action") or payload.get("recovery_action")
    if action:
        lines.append(f"Action: {str(action)[:400]}")
    elif status == "failed":
        lines.append("Action: inspect the run log listed in the Command Center.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# outbox
# ---------------------------------------------------------------------------

def default_chat_id() -> Optional[str]:
    import telegram_bot

    return telegram_bot.CHAT_ID


def enqueue(
    text: str,
    *,
    dedupe_key: str,
    operation: str = "",
    task_status: str = "",
    chat_id: Optional[str] = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """Queue one durable notification. Idempotent on ``dedupe_key``.

    A repeated enqueue of the same logical event is ignored, which is what keeps
    a retry loop from producing a notification storm.
    """
    notification_id = notification_id_for(operation, dedupe_key)
    payload = {
        "notification_id": notification_id,
        "chat_id": str(chat_id or default_chat_id() or ""),
        "text": str(text)[:3800],
        "operation": operation,
        "task_status": task_status,
        "attempts_allowed": max(1, int(max_attempts)),
        "dedupe_key": dedupe_key,
        "next_attempt_at": _now(),
    }
    event = lifecycle_storage.record_event(
        QUEUED,
        correlation_id=notification_id,
        stage=operation or None,
        outcome=task_status or None,
        detail=payload,
        event_key=f"{QUEUED}|{dedupe_key}",
    )
    return {"queued": True, "notification_id": notification_id, **event}


def notify_operation(
    operation: str,
    status: str,
    detail: Optional[Dict[str, Any]] = None,
    *,
    sport: Optional[str] = None,
    dedupe_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Record an operational event and queue its Telegram summary. Never raises.

    A notification failure is reported as a delivery problem and leaves the task
    result untouched.
    """
    payload = dict(detail or {})
    event_type = {
        "started": TASK_STARTED,
        "success": TASK_COMPLETED,
        "partial": TASK_COMPLETED,
        "failed": TASK_FAILED,
        "recovered": TASK_RECOVERED,
    }.get(status, TASK_COMPLETED)
    # The status is part of the identity: one operation reports both its start
    # and its completion, and a completion must never be swallowed as a
    # duplicate of the start event.
    key = f"{dedupe_key or operation}:{status}"
    try:
        publish_event(
            event_type,
            operation=operation,
            status=status,
            sport=sport,
            detail=payload,
            dedupe_key=key,
        )
        message = format_operation_message(operation, status, payload, sport=sport)
        if not telegram_notifications_allowed(operation):
            # The operation event above is already durable. The message text is
            # kept in the log instead of being queued for Telegram.
            logger.info(
                "Autonomous operational Telegram message suppressed (%s/%s): %s",
                operation,
                status,
                message.replace("\n", "; "),
            )
            suppressed = suppress_notification(
                notification_id_for(operation, key), operation=operation
            )
            return {
                "event": event_type,
                "notification": suppressed,
                "telegram_suppressed": True,
            }
        result = enqueue(
            message,
            dedupe_key=key,
            operation=operation,
            task_status=status,
        )
        return {"event": event_type, "notification": result}
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not queue notification for %s: %s", operation, exc)
        return {"event": event_type, "queued": False, "error": str(exc)}


def _notification_events() -> List[Dict[str, Any]]:
    return [
        event
        for event in lifecycle_storage.get_events(limit=2000)
        if str(event.get("event_type") or "").startswith("notification_")
    ]


def _fold_states(events: Optional[Iterable[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    """Reconstruct one state record per notification from the append-only log."""
    states: Dict[str, Dict[str, Any]] = {}
    for event in sorted(
        events if events is not None else _notification_events(),
        key=lambda item: str(item.get("occurred_at") or ""),
    ):
        detail = _detail(event.get("detail_json") or event.get("detail"))
        notification_id = detail.get("notification_id")
        if not notification_id:
            continue
        state = states.setdefault(
            notification_id,
            {
                "notification_id": notification_id,
                "state": "unknown",
                "attempts": 0,
                "attempt_log": [],
                "text": "",
                "operation": "",
                "task_status": "",
                "chat_id": "",
                "attempts_allowed": MAX_ATTEMPTS,
                "next_attempt_at": None,
                "last_error": None,
                "telegram_message_id": None,
                "created_at": event.get("occurred_at"),
                "updated_at": event.get("occurred_at"),
            },
        )
        event_type = event.get("event_type")
        state["updated_at"] = event.get("occurred_at")
        if event_type == QUEUED:
            state["state"] = "queued"
            state["text"] = detail.get("text") or state["text"]
            state["operation"] = detail.get("operation") or state["operation"]
            state["task_status"] = detail.get("task_status") or state["task_status"]
            state["chat_id"] = detail.get("chat_id") or state["chat_id"]
            state["attempts_allowed"] = int(detail.get("attempts_allowed") or MAX_ATTEMPTS)
            state["next_attempt_at"] = detail.get("next_attempt_at") or state["next_attempt_at"]
        elif event_type in (FAILED, RETRY_SCHEDULED):
            state["state"] = "retrying" if event_type == RETRY_SCHEDULED else "failed"
            state["attempts"] = int(detail.get("attempt") or state["attempts"] + 1)
            state["last_error"] = detail.get("error")
            state["next_attempt_at"] = detail.get("next_attempt_at")
            state["attempt_log"].append(
                {
                    "attempt": state["attempts"],
                    "at": event.get("occurred_at"),
                    "outcome": "failed",
                    "error": detail.get("error"),
                    "transport": detail.get("transport"),
                }
            )
        elif event_type == DELIVERED:
            state["state"] = "delivered"
            state["attempts"] = int(detail.get("attempt") or state["attempts"] + 1)
            state["telegram_message_id"] = detail.get("telegram_message_id")
            state["last_error"] = None
            state["next_attempt_at"] = None
            state["attempt_log"].append(
                {
                    "attempt": state["attempts"],
                    "at": event.get("occurred_at"),
                    "outcome": "delivered",
                    "transport": detail.get("transport"),
                }
            )
        elif event_type == ABANDONED:
            state["state"] = "abandoned"
            state["next_attempt_at"] = None
        elif event_type == HELD:
            # Credentials absent: still queued, nothing was attempted.
            state["state"] = "held"
            state["last_error"] = detail.get("reason")
            state["next_attempt_at"] = None
        elif event_type == SUPPRESSED:
            # This message will never be sent. It is not pending either.
            state["state"] = "suppressed"
            state["last_error"] = detail.get("reason")
            state["next_attempt_at"] = None
    return states


def pending(now: Optional[str] = None, states: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Notifications that are due for (re)delivery."""
    moment = _parse(now or _now()) or datetime.now(timezone.utc)
    due = []
    for state in (states or _fold_states()).values():
        if state["state"] not in ("queued", "retrying", "failed", "held"):
            continue
        if state["attempts"] >= state["attempts_allowed"]:
            continue
        next_at = _parse(state.get("next_attempt_at")) if state.get("next_attempt_at") else None
        if next_at and next_at > moment:
            continue
        due.append(state)
    return sorted(due, key=lambda item: str(item.get("created_at") or ""))


def _backoff(attempt: int) -> int:
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** max(0, attempt - 1)))


def dispatch(
    limit: int = 20,
    *,
    transport: Optional[Callable[[str], Dict[str, Any]]] = None,
    now: Optional[str] = None,
    states: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deliver due notifications. Reports per-notification outcomes.

    ``transport`` receives the message text and returns the Telegram API
    response. The default transport is ``telegram_bot.send_message``. Delivery
    is only recorded after the response contains ``ok: true``.
    """
    import telegram_bot

    default_transport = transport is None
    send = transport or telegram_bot.send_message
    folder = states or _fold_states()
    due = pending(now=now, states=folder)
    attempted = delivered = failed = held = suppressed = 0
    results: List[Dict[str, Any]] = []

    for state in due[: max(1, int(limit))]:
        # A message queued before the suppression was in place is drained here,
        # not delivered: a delayed autonomous STARTED or COMPLETE must not
        # arrive later as if the suppression had not happened.
        if not telegram_notifications_allowed(state.get("operation")):
            suppressed += 1
            results.append(
                suppress_notification(
                    state["notification_id"], operation=state.get("operation") or ""
                )
            )
            continue
        # Addressability only matters for the real Telegram transport. A caller
        # that injects its own transport owns its addressing, so an unset
        # TELEGRAM_CHAT_ID must not make an in-process delivery look abandoned.
        # An unconfigured transport holds the notification instead: the durable
        # event is preserved and delivered once credentials exist, and it is
        # never counted as sent.
        if default_transport and not state.get("chat_id"):
            held += 1
            lifecycle_storage.record_event(
                HELD,
                correlation_id=state["notification_id"],
                stage=state.get("operation") or None,
                outcome="held",
                detail={
                    "notification_id": state["notification_id"],
                    "reason": "no_chat_id_configured",
                    "owner_action": "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID",
                },
                event_key=f"{HELD}|{state['notification_id']}",
            )
            results.append(
                {
                    "notification_id": state["notification_id"],
                    "state": "held",
                    "reason": "no_chat_id_configured",
                }
            )
            continue

        attempted += 1
        attempt = state["attempts"] + 1
        try:
            response = send(state["text"])
        except Exception as exc:
            response = {"ok": False, "error": str(exc)}
        ok = bool(isinstance(response, dict) and response.get("ok"))
        message_id = None
        if ok:
            message_id = (response.get("result") or {}).get("message_id")

        if ok:
            delivered += 1
            lifecycle_storage.record_event(
                DELIVERED,
                correlation_id=state["notification_id"],
                stage=state.get("operation") or None,
                outcome="delivered",
                detail={
                    "notification_id": state["notification_id"],
                    "attempt": attempt,
                    "telegram_message_id": message_id,
                    # Only the real transport reaches Telegram. An injected
                    # transport is a controlled test and must never be
                    # recorded in a way that reads as a delivered message.
                    "transport": "telegram" if default_transport else "injected_test",
                    "verified_receipt": bool(default_transport),
                },
                event_key=f"{DELIVERED}|{state['notification_id']}|{attempt}",
            )
            results.append(
                {
                    "notification_id": state["notification_id"],
                    "state": "delivered",
                    "attempt": attempt,
                    "telegram_message_id": message_id,
                }
            )
        else:
            failed += 1
            error = ""
            if isinstance(response, dict):
                error = str(response.get("error") or response.get("description") or "")[:400]
            if not error:
                error = "transport returned a non-ok response"
            if attempt >= state["attempts_allowed"]:
                lifecycle_storage.record_event(
                    ABANDONED,
                    correlation_id=state["notification_id"],
                    stage=state.get("operation") or None,
                    outcome="abandoned",
                    detail={
                        "notification_id": state["notification_id"],
                        "attempt": attempt,
                        "error": error,
                        "reason": "max_attempts_exhausted",
                    },
                    event_key=f"{ABANDONED}|{state['notification_id']}|{attempt}",
                )
                new_state = "abandoned"
            else:
                next_at = (
                    (_parse(now) or datetime.now(timezone.utc))
                    + timedelta(seconds=_backoff(attempt))
                ).isoformat()
                lifecycle_storage.record_event(
                    RETRY_SCHEDULED,
                    correlation_id=state["notification_id"],
                    stage=state.get("operation") or None,
                    outcome="retry_scheduled",
                    detail={
                        "notification_id": state["notification_id"],
                        "attempt": attempt,
                        "error": error,
                        "next_attempt_at": next_at,
                    },
                    event_key=f"{RETRY_SCHEDULED}|{state['notification_id']}|{attempt}",
                )
                new_state = "retrying"
            results.append(
                {
                    "notification_id": state["notification_id"],
                    "state": new_state,
                    "attempt": attempt,
                    "error": error,
                }
            )

    return {
        "due": len(due),
        "attempted": attempted,
        "delivered": delivered,
        "failed": failed,
        "held": held,
        "suppressed": suppressed,
        "results": results,
        "telegram_configured": bool(telegram_bot.TELEGRAM_TOKEN and telegram_bot.CHAT_ID),
    }


# ---------------------------------------------------------------------------
# status & health
# ---------------------------------------------------------------------------

def status(states: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Delivery and operational status for the Command Center."""
    folder = states or _fold_states()
    counts: Dict[str, int] = {}
    undelivered: List[Dict[str, Any]] = []
    for state in folder.values():
        counts[state["state"]] = counts.get(state["state"], 0) + 1
        if state["state"] in ("queued", "retrying", "failed", "abandoned", "held"):
            undelivered.append(state)

    last_delivered = max(
        (s for s in folder.values() if s["state"] == "delivered"),
        key=lambda s: str(s.get("updated_at") or ""),
        default=None,
    )
    last_failed = max(
        (s for s in folder.values() if s["state"] in ("failed", "retrying", "abandoned")),
        key=lambda s: str(s.get("updated_at") or ""),
        default=None,
    )
    return {
        "counts": dict(sorted(counts.items())),
        "total": len(folder),
        "undelivered": sorted(undelivered, key=lambda s: str(s.get("updated_at") or ""), reverse=True)[:10],
        "undelivered_count": len(undelivered),
        "last_delivered": last_delivered,
        "last_failed": last_failed,
        "telegram_configured": bool(_telegram_configured()),
    }


def _telegram_configured() -> bool:
    import telegram_bot

    return bool(telegram_bot.TELEGRAM_TOKEN and telegram_bot.CHAT_ID)


def recent_events(limit: int = 15) -> List[Dict[str, Any]]:
    """Most recent operational events (task signals), newest first."""
    return [
        event
        for event in lifecycle_storage.get_events(limit=max(limit * 3, limit))
        if not str(event.get("event_type") or "").startswith("notification_")
    ][:limit]


def last_by_operation() -> Dict[str, Dict[str, Any]]:
    """Last success and last failure per operation, newest first."""
    summary: Dict[str, Dict[str, Any]] = {}
    for event in lifecycle_storage.get_events(limit=500):
        event_type = event.get("event_type")
        detail = _detail(event.get("detail_json") or event.get("detail"))
        operation = detail.get("operation") or event.get("stage") or "unknown"
        entry = summary.setdefault(operation, {"operation": operation})
        if event_type == TASK_FAILED and "last_failure" not in entry:
            entry["last_failure"] = {
                "at": event.get("occurred_at"),
                "error": detail.get("error"),
            }
        elif event_type == TASK_COMPLETED and "last_success" not in entry:
            entry["last_success"] = {"at": event.get("occurred_at")}
        elif event_type == TASK_STARTED and "last_started" not in entry:
            entry["last_started"] = {"at": event.get("occurred_at")}
        if not entry.get("ever_ran") and event_type in (TASK_STARTED, TASK_COMPLETED, TASK_FAILED):
            entry["ever_ran"] = True
    return summary


def scheduler_status() -> Dict[str, Any]:
    """Whether autonomous schedules are enabled, from the repo variable.

    Without an authenticated GitHub token this is reported as unknown rather
    than guessed: a missing variable read is not evidence that a job ran or did
    not run.
    """
    enabled = (
        os.environ.get("AUTONOMOUS_SCHEDULES_ENABLED")
        or getattr(config, "AUTONOMOUS_SCHEDULES_ENABLED", None)
    )
    if enabled is None or str(enabled).strip() == "":
        return {
            "enabled": None,
            "state": "unknown",
            "reason": "AUTONOMOUS_SCHEDULES_ENABLED is not readable in this environment",
            "owner_action": "set repository variable AUTONOMOUS_SCHEDULES_ENABLED=true",
        }
    return {
        "enabled": str(enabled).strip().lower() in ("true", "1", "yes"),
        "state": "enabled" if str(enabled).strip().lower() in ("true", "1", "yes") else "disabled",
    }


def database_health() -> Dict[str, Any]:
    """One bounded read against the configured store."""
    try:
        import storage

        identities = storage.list_team_identities("football")
        return {
            "state": "ok",
            "dialect": "postgres" if storage.is_neon() else "sqlite",
            "team_identity_rows": len(identities),
        }
    except Exception as exc:
        return {"state": "error", "error": str(exc)[:400]}


def provider_health() -> Dict[str, Any]:
    try:
        import provider_health as provider_health_module

        return provider_health_module.snapshot()
    except Exception as exc:  # pragma: no cover - defensive
        return {"state": "error", "error": str(exc)[:200]}


def health_report() -> Dict[str, Any]:
    """Combined health used by ``/notifications`` and ``/jobs``."""
    return {
        "generated_at": _now(),
        "database": database_health(),
        "scheduler": scheduler_status(),
        "notifications": status(),
        "providers": provider_health(),
    }
