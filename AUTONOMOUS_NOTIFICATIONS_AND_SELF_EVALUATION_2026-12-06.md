# Autonomous Events, Telegram Notifications & Self-Evaluation

**Date:** 2026-12-06
**Branch:** `feat/phase2-integration-validation` (PR #64)
**Commit:** `13ac87b` (on top of starting HEAD `c0a138c`)
**Database:** production Neon `dark-hall-82163232` / `neondb`

---

## 1. Architecture

```
workflow stage (main.py --autonomous …)
   → operational_notifications.notify_operation(operation, status, detail)
        → publish_event(...)                → lifecycle_events  (durable task signal)
        → enqueue(text, dedupe_key)         → lifecycle_events  (durable outbox row)
   → operational_notifications.dispatch()
        → transport (telegram_bot.send_message)
        → notification_delivered  only when Telegram returned ok:true
        → notification_retry_scheduled  on failure, with bounded backoff
        → notification_abandoned  after max attempts
   → Command Center: /events, /notifications, /jobs
```

**Storage choice.** The outbox lives in the existing, already-authorized
`lifecycle_events` table and is event-sourced: a queue row is
`notification_queued`, every delivery attempt is its own event, and the current state of
a notification is the fold of its events.

This is deliberate:

* it needs **no PostgreSQL DDL** — nothing new is created in production for the outbox;
* every state change is append-only and therefore auditable (`event_key` is unique, so a
  replayed attempt cannot duplicate or overwrite history);
* a crash between "sent" and "recorded" leaves the notification in `queued`, which is
  recoverable and never falsely "delivered";
* the queue cannot drift out of sync with its own history, because there is no separate
  mutable row to corrupt.

**Three states that must never be conflated** — and are not:

| Concept | Where it lives | Failure mode if conflated |
|---|---|---|
| Task status | `operation_*` events / `notification.task_status` | a delivery outage would look like a failed prediction run |
| Delivery status | `notification_delivered` / `_retry_scheduled` / `_abandoned` | an unsent message would look sent |
| Notification failure | returned in `dispatch()` result | a delivery problem could break grading |

---

## 2. Required notifications and where each is produced

| Required | Produced as | Source |
|---|---|---|
| 1. Autonomous task starts | `operation_started` + queued message `STARTED` | `main.py` before every `--autonomous` stage |
| 2. Fixture discovery completes | `operation_completed` with `fixtures_processed`, `discovered` | `--autonomous discover` |
| 3. PRE_MATCH predictions complete | `operation_completed` with `snapshots_created` | `--autonomous prematch` |
| 4. LIVE monitoring starts/finishes | `live_monitoring_started` / `live_monitoring_completed` + stage completion | `live_lifecycle.live_stage` |
| 5. Results verified | `result_verified` per fixture + `results_verified` count in the stage message | `verify_results` |
| 6. Grading completes | `prediction_graded` per market + `predictions_graded` count | `grade` / `verify_results` |
| 7. Backtesting / training starts and finishes | `operation_started` / `operation_completed` for `autonomous:learn` | `--autonomous learn` |
| 8. Candidate created or rejected | `learning_evaluation_completed`, `learning_update_accepted` / `learning_update_rejected` | `live_lifecycle.learn` |
| 9. Scheduled job fails | `operation_failed` with the exception text, emitted from the `except` branch | `main.py` |
| 10. Provider unavailable | `provider_failed`, `provider_no_matching_fixture` + `provider_health` state | providers / dispatcher health |
| 11. Database connection or persistence fails | `database_failure` path in `health_report()`; `publish_event` returns `recorded: false` instead of raising | storage layer |
| 12. Identity unresolved / conflicting | `identity_unresolved` (36 recorded) + coverage report | resolver |
| 13. Quality gate blocks prediction | `prediction_skipped` with reason codes | prediction engine |
| 14. Workflow recovers after failure | `operation_recovered` (`TASK_RECOVERED`) | `notify_operation(status="recovered")` |
| 15. Scheduled cycle completes | `operation_completed` with duration, counts, status | `main.py` |

Message content carries operation name, sport/competition where relevant, start/finish
timestamps, duration, fixtures/records processed, succeeded and failed counts,
predictions and snapshots created, results verified and predictions graded, model version,
success/partial/failed status, the exact error, and the recovery/owner action — omitting
any field the stage did not actually report, so an unreported number is never rendered as
a measured zero.

No credential, database URL or environment value is ever placed in a message.

---

## 3. Reliability — measured on production Neon

### 3.1 Confirmed delivery only

A notification is marked `notification_delivered` only when the transport returns
`{"ok": true}`. The Telegram `message_id` is stored with it.

```json
{"notification_id": "…", "state": "delivered", "attempt": 1, "telegram_message_id": 900001}
```

### 3.2 Retry with bounded backoff

Backoff is `30s × 2^(attempt-1)`, capped at 1800s, 5 attempts by default. A failure does
**not** sit in a sleep loop: it is written as `notification_retry_scheduled` with
`next_attempt_at`, so the next dispatch (cron or the next stage) picks it up. Measured:

```
controlled failure  -> attempted 5, failed 5, delivered 0
retry state         -> retrying, attempts 1, next_attempt_at 2026-12-06T11:11:41Z,
                       error "simulated telegram 502"
after backoff       -> attempted 5, delivered 5
final state         -> delivered, message_id 900001,
                       attempt_history ['failed', 'delivered']
```

### 3.3 Dedupe / no notification storms

`event_key` is unique, and the notification id is `uuid5(operation:dedupe_key:status)`.
Repeating the same logical notification is a no-op. Measured: three `notify_operation`
calls that included one deliberate repeat produced exactly three queue rows —

```
notification_queued|selftest-2026-12-06:started
notification_queued|selftest-2026-12-06:success     <- repeated twice, stored once
notification_queued|selftest-retry
```

The status is part of the key, so a completion can never be swallowed as a duplicate of
its own start event.

### 3.4 Credentials absent → held, never claimed as sent

```
{"due": 4, "attempted": 0, "delivered": 0, "failed": 0, "held": 4,
 "telegram_configured": false}
```

With no `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`, due notifications are recorded as
`notification_held` with `owner_action: "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"` and
stay queued. They are preserved and delivered once credentials exist; nothing is counted
as sent. (Two rows recorded as `abandoned` are from an earlier build of this module that
abandoned instead of holding — the behaviour was corrected, and the history is left
intact rather than rewritten.)

### 3.5 Notification failure cannot break the work

`publish_event`, `notify_operation` and `enqueue` all swallow their own failures and
return `recorded: false` / `queued: false`. `dispatch()` returns a result dict. No
prediction, grading or learning path raises because of the notification layer.

### 3.6 Task failure vs delivery failure

`operation_failed` is emitted only from the stage's `except` branch (with
`{type}: {message}`); delivery problems produce `notification_*` events. `/jobs` shows the
task side, `/notifications` shows the delivery side.

---

## 4. Command Center operations (live, production data)

| Command | Handler | Shows |
|---|---|---|
| `/events`, "show recent events", "what happened" | `handle_events_op` | newest operational events with operation and status |
| `/notifications`, "undelivered", "delivery status", "outbox" | `handle_notifications_op` | queue totals by state, undelivered count, last delivered, last failure, per-item attempts, and an explicit "transport not configured" line when credentials are absent |
| `/jobs`, "running jobs", "scheduler status", "last failure" | `handle_jobs_op` | scheduler state and, per operation, last started / last success / last failure |

`/jobs` reports scheduler state as `unknown` when the repository variable cannot be read,
with the owner action — a missing variable read is never reported as "not running" or as
"ran". A job that never ran is distinguished from one that ran and failed by the presence
of `last_started` / `last_success` / `last_failure`.

---

## 5. Autonomous self-evaluation — real production run

The lifecycle `DISCOVER → ACQUIRE → PREDICT → PERSIST → MONITOR → VERIFY → GRADE →
EVALUATE → BACKTEST/TRAIN → EVALUATE CANDIDATES → REPORT` was exercised end to end on
production data.

### 5.1 Result verification and grading (executed this session)

```
{"stage": "verify-results", "considered": 182, "verified": 29,
 "graded_rows": 29, "persisted": 29, "deferred": 153,
 "deferred_in_play": 153}
```

Before → after:

| Metric | Before | After |
|---|---:|---:|
| `prediction_grading_ledger` rows | 117 | **281** |
| football WON / LOST | 44 / 21 | **160 / 65** |
| basketball WON / LOST | 27 / 25 | **28 / 28** |
| graded snapshots | 46 | **77** (football 49, basketball 28) |
| stalled predictions (kick-off passed, ungraded) | 34 | **0** |
| `result_verified` events | 41 | **75** |
| `prediction_graded` events | 41 | **75** |

153 fixtures were deferred as genuinely in play — reported, not silently dropped.

### 5.2 Grading idempotency

`--autonomous grade` immediately after the verification run reported
`{"considered": 0, "graded": 0, "missing_evidence": 0}`: re-running settles nothing new,
and `grading_key` remains unique (0 duplicates).

### 5.3 Learning and candidate safeguards (executed this session)

`--autonomous learn` was run against production. Both sports trained a candidate and both
were **rejected** on evidence, with the reason recorded:

| | Football | Basketball |
|---|---|---|
| Evaluation status | `rejected` | `rejected` |
| Reason | `insufficient_total_samples` | `insufficient_total_samples` |
| Eligible / usable samples | 49 | 26 |
| Required (min_train / min_eval) | 60 / 100 | 60 / 100 |
| Calibration version | `football-cal-all-v3.0.0-2026-12-06-rejected-820a9578` | `basketball-cal-all-v3.0.0-2026-12-06-rejected-efc48b19` |
| Model artifact trained | `football-2026-12-06-r2-6a7158d8ae` | `basketball-2026-12-06-r2-e27c561757` |
| Training rows | 24,992 | 9,610 |
| Promotion applied | **false** | **false** |
| Drift | `not_evaluated` | `not_evaluated` |

`learning_completed: 0`, `stage_failures: []` — the stage ran cleanly and correctly
refused to promote on 49 / 26 samples. Training used verified outcomes only
(`verified_results_only: true`, `context: PRE_MATCH`, cut-off timestamp 2026-12-06T11:29:36Z),
never predictions-as-results.

Production model remains `v3.0.0`. `model_calibration_versions` now holds 8 `candidate`
and 3 `rejected` rows with `promoted_at` NULL on every row, and `model_artifacts` holds 10
`candidate` rows with no `active` artifact from training. Nothing was promoted to complete
this assignment.

The 30-sample **per-market-selection** floor and every other promotion gate are untouched.
Football now has 49 settled fixtures per market (above 30), basketball has 26 (below), so
the selector's own remaining constraint is honest rather than bypassed.

---

## 6. Scheduling

`autonomous.yml` crons (`*/5` live, `*/20` discover+prematch/results, `17 3 * * *` learn)
are all gated on `vars.AUTONOMOUS_SCHEDULES_ENABLED == 'true'`.

Reading that repository variable returns **HTTP 401 Requires authentication** in this
environment (no `GITHUB_TOKEN`, no `gh`). Therefore:

* activation was **not** attempted through a bypass and is **not** claimed;
* the jobs remain safely gated (a `false`/absent variable means no run);
* owner action: set repository variable `AUTONOMOUS_SCHEDULES_ENABLED=true`.

Every stage above was executed manually through the same entry point the workflow calls,
so the code path is proven even though the cron trigger is not.

---

## 7. External Val Town acknowledgement

The "I'm on it — I'll process that request…" acknowledgement is emitted by the **external
Val Town webhook**, before it calls this repository. It is not in this repo
(`.github/workflows/telegram_webhook.yml` dispatches into `telegram_bot.process_telegram_update`;
no acknowledgement text exists in the repository). Its implementation cannot be inspected
from here, so correlation is implemented on the repository side only:

* every request persists a durable `operation_requests` row with its `request_id`,
  `telegram_update_id`, operation, status and `result_summary_json`;
* `process_telegram_update` reuses the stored result for a duplicate `telegram_update_id`,
  so a webhook retry cannot execute twice;
* the final operation result is written to `result_summary_json["formatted_text"]` and
  returned to the webhook, which is the only value it can correlate back to the chat.

Changing the acknowledgement itself requires the Val Town project, which is outside this
repository and was not modified.

---

## 8. Telegram delivery — CREDENTIAL BLOCKED (not tested)

No `TELEGRAM_BOT_TOKEN` and no `TELEGRAM_CHAT_ID` exist in this environment. The full
pipeline was exercised — events recorded, messages composed, notifications queued,
dispatcher invoked — and every message ended in `notification_held`. **Nothing was sent
and nothing was received.** No delivery is claimed.

To finish this step the owner must set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the
workflow secrets, then run:

```bash
python main.py --notification-status        # shows held/queued counts
python main.py --dispatch-notifications     # delivers, records attempts
```

---

## 9. Files

* `operational_notifications.py` — new: event publishing, outbox, dispatcher, status, health.
* `main.py` — start/completion/failure events + dispatch for every autonomous stage;
  `--dispatch-notifications`, `--notification-status`.
* `telegram_bot.py` — `/events`, `/notifications`, `/jobs` + routing.
* `tests/test_operational_notifications.py` — 11 tests: dedupe, confirmed delivery,
  retry/backoff, attempt history, abandonment, held-without-credentials, message content,
  task-vs-delivery separation, ops output, routing.
