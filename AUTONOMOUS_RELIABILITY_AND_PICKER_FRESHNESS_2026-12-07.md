# Autonomous reliability, prediction freshness and one market picker — 2026-12-07

Scope: parts 2–6 of the master assignment, on top of the merged PR #64
(`main` = `758f6865e3530f34acdc86cd8cd4868d2006e23a`, a squash merge whose tree is
identical to the previous task branch tip `795923a`).

Every claim below is labelled as one of: **code**, **focused local check**,
**production Neon (read-only)**, **GitHub Actions**, **Telegram delivery**.

---

## 1. Root cause of the cancelled "Discovery and pre-match snapshots" job

Evidence: production Neon timing measurements + code inspection. The screenshot
itself (24m36s discovery, cancelled at 25m16s) is **not** available to this
session; the job's structural cause is established from measurements, not from
the run log.

`storage._connect()` opens a **new Neon connection on every call**. Measured from
this runner against the production pooled endpoint:

| call | measured |
| --- | --- |
| `storage.get_team_identity_by_provider` | 670 ms |
| `storage.get_team_identities_by_normalized_name` | 663 ms |
| `team_alias_knowledge.alias_rows` (cold) | 452 ms |

Discovery resolved **two participant names per fixture** (`_persist_identity` →
`_canonical_team_id` → `team_identity.resolve_canonical_team_id`), and each
resolution made up to four such reads (provider mapping, normalized name,
league-scoped stripped name, alias registry). With ~277 fixtures in the reported
run that is ~1 000 identity reads at ~0.7 s each — the same order as the observed
24 minutes. The job did not hang on a provider; it spent its window on
**per-team identity round trips**.

## 2. Discovery fixes

### 2.1 One identity read per sport per run (measured 41.9×)

`team_identity` now has a bounded **resolution scope**
(`begin_resolution_scope()` / `end_resolution_scope()`, opened by
`live_lifecycle.discover()`). Inside a scope:

* the whole `team_identities` table for the sport is read **once** and indexed in
  memory (`_identity_index`);
* every resolution is memoised by (sport, provider, provider-team-id, normalized
  name, competition, auto-register), including a memoised *failure*, so a
  placeholder or an unknown club is not looked up twice;
* the merged config + catalogue alias map is built once instead of once per name;
* writes through `register_canonical_team_identity` / `_persist_bootstrapped_identity`
  invalidate the index, so a mapping written inside a scope is visible immediately.

Outside a scope nothing is cached: the original per-call reads are unchanged, so
every existing caller and test keeps its previous behaviour.

Measured on **production Neon, read-only**, 20 distinct real clubs resolved twice
(40 lookups) — "pre-fix" = the same code with the scope reset before every call,
which forces the per-lookup reads the old path made:

```
no scope cache (pre-fix behaviour): 42.344s total, 1058.6 ms/lookup, resolved 40/40
one resolution scope (fix):          1.009s total,   25.2 ms/lookup, resolved 40/40
speedup: 41.9x
```

`live_lifecycle.discover()` now also returns per-stage timings and separable
counts, so a run can never report discovery success as prediction success:

```
timings_ms: {provider_acquisition, identity_and_persistence}
counts: discovered, tracked, unresolved, identity_failures, identity_resolved,
        deferred_placeholders, persisted, merged_fixtures, unmatched_fixtures,
        provider_conflicts
```

### 2.2 Real-team identity failures corrected

Both names from the screenshot were checked against production storage before any
alias was written:

| ESPN name | existing canonical identity | alias added |
| --- | --- | --- |
| `RB Salzburg` (league 3) | `football_team_rb_salzburg` (openfootball_json/txt) | `("rb salzburg", 3)` |
| `Sparta Prague` (league 3) | `football_team_sparta_praha` (uefa_match_v5, league 3) | `("sparta prague", 3)` |

Why they failed: the resolver's exact-name step is competition scoped, so
`rb salzburg` stored in league 2 and `sparta praha` (different spelling) never
matched an ESPN league-3 lookup, and there was no configured alias. Both aliases
are competition-scoped and target an identity the club **already has**; no new
canonical team is created and no existing mapping is rewritten. See
`config.py` → `FOOTBALL_CANONICAL_TEAM_ALIASES`.

Not corrected (reported, not merged): RB Salzburg already carries three
canonical ids across providers (`football_team_rb_salzburg`,
`football_team_2_red_bull_salzburg`, `football_team_salzburg`), and Sparta Praha
two. Consolidating those is the pre-existing identity split, which stays a
review item and is never merged automatically.

### 2.3 NBA `TBD` placeholders are deferred, not resolved

`live_lifecycle` now classifies provider placeholders before identity work:
name in `{TBD, TBA, TBC, unknown, none, ?}` or a **negative** provider team id.
A placeholder fixture is:

* persisted with its provider namespace and native id, stage `DISCOVERED`,
  `error_class = deferred_placeholder_participant` (so it can never reach
  pre-match prediction — `prematch()` requires both canonical team ids);
* **never** given a canonical identity (the focused test asserts zero identity
  calls);
* revisited on a later cycle and updated in place when ESPN publishes real
  participants;
* never allowed to downgrade a fixture whose identity was already resolved
  (the row keeps its stage; only the observation is recorded).

## 3. Failure reporting that survives a timeout

The four in-job `if: failure()` steps could not report the incident: a job
timeout kills the runner before a later step runs. Replaced by a **separate
`notify` job** with `needs: [live, prematch, results, learning]` and
`if: always()`, which records the outcome of *every* stage through the existing
durable outbox (`--notify-event`, `--notify-correlation ${GITHUB_RUN_ID}-run-outcome`).
`cancelled`/`timed_out` map to `failed`, never to success.

Ordering is now explicit: `results` needs `prematch`, `learning` needs `results`,
`live` stays independent. `cycle` can no longer start learning against stale
grading or grade before discovery finished.

## 4. Telegram prediction freshness and lifecycle routing

### 4.1 Snapshot association

`_lifecycle_snapshot()` previously returned the first `PRE_MATCH` snapshot for a
**provider fixture id**, with no kickoff, status or age check. It now:

* requires the snapshot's kickoff to equal the lifecycle row's kickoff (a
  rescheduled fixture keeps its provider id but is a different fixture instance);
* reports the snapshot unchanged when the row has no kickoff.

### 4.2 Freshness rule (none existed)

`config.PREMATCH_SNAPSHOT_MAX_AGE_HOURS` (default **24 h**, env-overridable) is
the documented **display** horizon. A snapshot beyond it is `STALE_SNAPSHOT` and
is reported with its age rather than offered as current. Kickoff and status are
absolute and always win over age. If the lifecycle's last refresh failed and the
snapshot is older than one refresh interval, it is also stale: it can no longer
claim to be the current cycle's result.

History: this document first described a 168-hour horizon. That value was
changed to 24 hours by PR #67; the implementation and this text now agree.

### 4.3 Refresh generation and immutable snapshots

A saved snapshot stays at stage `PREMATCH_SNAPSHOT_SAVED`. It is never moved
backwards to be refreshed, because doing so would break the result-grading
association of the snapshot that already exists.

Instead, freshness is a property of the *generation*:

* `config.PREMATCH_REFRESH_INTERVAL_HOURS` (default **6 h**) defines a
deterministic bucket. `live_lifecycle._cycle_generation()` derives the same
`g<number>` string from the same instant in every process, so a retry or a
second worker cannot invent a different generation.
* The generation is part of the snapshot's idempotency key:
  `<sport>:<fixture_id>:PRE_MATCH:<kickoff>:<generation>`.
* `lifecycle_storage.claim_prediction_cycle()` claims a generation with one
  conditional `UPDATE ... WHERE prediction_cycle_key IS NULL OR
  prediction_cycle_key <> <key>`. Only one worker can change the key.
* A new generation inserts a **new immutable snapshot**. The previous snapshot
  is never updated or deleted; it stays the record of what the model said at
  that time.
* A snapshot in the current generation is reused: repeated requests and every
  20-minute autonomous cycle call `prediction_snapshot_id_for_key()` and do no
  prediction work when it already exists.
* One snapshot per generation is enforced by the snapshot insert itself: the
  write takes a PostgreSQL advisory lock on the idempotency key before its
  check-then-insert, so even two workers that both reach the insert persist one
  row.

### 4.4 Failure and recovery behaviour

| case | behaviour |
| --- | --- |
| claim cannot be won (another worker owns the generation) | the row is re-read; if the generation's snapshot exists, no work is done |
| worker crashed after the claim, before the insert | the stored key has no snapshot; the pre-match queue keeps the row eligible (`refresh_recovered`) and the retry inserts the one snapshot for the generation |
| refresh fails (provider or model error) | the lifecycle keeps its stage, the error is recorded, and the old snapshot is labelled `STALE_SNAPSHOT` once it is older than one refresh interval |
| kickoff changed | the snapshot key contains the kickoff instant, so the old snapshot is a different fixture instance and is never attached to the new kickoff |
| match started or finished | routed to LIVE monitoring or result verification; a PRE_MATCH snapshot is never presented as a new prediction |

### 4.6 Complete-day requests

An unrestricted request such as "Predict today football games" is explicitly
`ALL_FIXTURES` (`"ALL"`), never `1` and never an arbitrary default. An explicit
number ("top 5", "3 games") stays an exact cap. A combined request keeps every
sport it named. `list_tracked(limit=None)` and `prematch(limit=None)` walk
stable SQL pages until the scoped window is exhausted, so no first page or
500-row page can truncate the answer. Telegram replies are split on block
boundaries into chunks below the message size limit, and the reply reports
discovered / tracked / eligible / generated / saved / stale / failed counts
separately.

### 4.3 Routing

`_fixture_lifecycle_state()` classifies every row from stored facts:

| state | treatment |
| --- | --- |
| `UPCOMING` (kickoff in future, no start status) | may receive a fresh `PRE_MATCH` prediction |
| `IN_PLAY` | routed to LIVE monitoring; the original snapshot is reported with its timestamp, never as a new prediction |
| `FINISHED` (FT/AET/PEN or a verified/paid lifecycle stage) | routed to result verification and grading |
| `POSTPONED` (PST/CANC/CANC/ABD/SUSP/AWD/WO) | no prediction until the schedule is confirmed |
| `UNKNOWN` (kickoff passed > 3 h, no status) | reported as unresolved, not guessed |

Predictions are never mixed with in-play/finished fixtures, and every excluded
bucket is explained in the reply. A returned prediction list is never followed by
a "no fixtures tracked" line (pinned by a focused test).

## 5. Incident report — Heerenveen vs SC Cambuur (snapshot 74)

Production Neon, read-only:

| field | value |
| --- | --- |
| fixture / lifecycle | `401875524` / `football:espn_soccer:401875524` |
| provider / league | `espn_soccer` / 88 (Eredivisie) |
| kickoff | `2026-12-06T11:15Z` (12:15 WAT) |
| snapshot 74 created | `2026-12-01T10:24:08Z` |
| prediction timestamp / data cutoff | `2026-12-01T10:24:07Z` / `2026-12-01T10:24:05Z` |
| reply received | ~`2026-12-06T13:54Z` — **2 h 39 min after kickoff** |
| current lifecycle stage | `HISTORICAL_RECORD_UPDATED`, `provider_status = FT` |
| `confidence_json` contains `market_selection` | **no** |

**Root cause (confirmed):** the snapshot itself was a legitimate pre-match
prediction for that kickoff, but Telegram had no lifecycle or freshness contract:
`_lifecycle_snapshot()` returned it for a fixture that had already started, and
the concise renderer, finding no persisted selector decision, printed the
fallback text *"prediction available, but no market passed the selection
threshold"*. The match had in fact kicked off and finished.

**Fix:** §4. On the same input the fixture is now `IN_PLAY`/`FINISHED`, the
snapshot is reported as the original record with its own timestamp, and a
snapshot with no selector decision renders as `SELECTION NOT RECORDED`, never as
an abstention.

## 6. NO STRONG MARKET audit (part 6)

Picker replay of snapshot 74's markets, at the snapshot's own evidence cutoff,
against the production graded ledger (read-only, current `select_best_market`):

```
status: INSUFFICIENT_DATA | reason: no_market_meets_evidence_gate
abstention_detail: {'insufficient_evidence': 30}
double_chance home_or_draw p=0.759 conf=INSUFFICIENT_DATA n=0 reason=insufficient_evidence
```

* **Exact Double Chance outcome:** `home_or_draw`, p = **0.7593** (raw, uncalibrated —
  `calibration_status: UNAVAILABLE`, `is_calibrated: false`).
* **Why it was not selected:** not because 76 % is "not good enough", but because
  **every** one of the 30 candidates had **zero settled examples** before
  `2026-12-01T10:24Z`. The evidence gate had no track record to rank with.
* **Classification:** `CORRECT_ABSTENTION` for the selection decision **plus**
  `DISPLAY_OR_METADATA_DEFECT` for the reply — snapshot 74 stored no selector
  decision at all, so the "no market passed the selection threshold" reason was
  invented by the renderer. Both are now visible: real abstentions show
  `Rejections: <reason>=<count>`, missing metadata shows `SELECTION NOT RECORDED`.
* No threshold, confidence, calibration or quality safeguard was changed.

## 7. One market picker for production and backtesting

`market_intelligence.evaluate_candidate_set()` is now the single gate/ranking
implementation: `select_best_market()` derives evidence from the settled ledger,
`multi_market_backtest.select()` derives it from a chronological evidence pool,
and **both call the same function** for eligibility, `MIN_SELECTION_PROBABILITY`,
`ELIGIBLE_GRADES`, the `(lift_wilson_low, CI lower bound, probability)` ranking
and abstention status. The backtest's private `_rank_key` copy is deleted.

A focused test asserts production and backtest return the same selection and the
same rejection counts for identical inputs.

## 8. The eight 2026-12-02 fixtures returned on 2026-12-06

Production Neon: the eight reported pairings are exactly snapshots **1–8**,
created `2026-12-01T00:09:39Z`–`00:10:19Z`, all kicking off **2026-12-02**
18:00–20:15Z (Real Sociedad–Real Madrid, Chelsea–Crystal Palace,
Liverpool–Sunderland, Man City–Leeds, Bournemouth–Brighton, Aston Villa–Everton,
Brentford–Arsenal, Newcastle–Man Utd).

Confirmed: those are stored pre-match snapshots for fixtures that had already
been played by 2026-12-06, and the old code had no kickoff/status check that
could exclude them from a later "today" reply. Under the new contract they are
`FINISHED` and are reported as finished, never as current predictions.

Not established: whether the two messages (the list and the trailing
"No football fixture was tracked for that day.") came from one request or two.
That string is produced only by the team-filter branch when zero results are
returned, and no Telegram message log is stored, so the exact request sequence is
**unrecoverable from the database** (blocked, not inferred).

## 9. Verification performed

* `tests/test_prediction_lifecycle_contract.py` — 20 new focused tests
  (routing, kickoff-matched snapshots, freshness horizon, missing-selection
  rendering, placeholder deferral, no downgrade, evidenced aliases, fail-closed
  unknown team, no repeated DB reads, shared picker).
* Regression batch (telegram, live pipeline, identity, market, notifications,
  backtest wiring): **116 + 179 + 59** tests green across runs.
* Two existing assertions were updated because the behaviour they pinned was the
  defect: the concise reply for a snapshot with no selector decision now says
  `SELECTION NOT RECORDED` instead of claiming an abstention, and the lifecycle
  test asserts the same. No assertion was weakened; a new test pins that a real
  recorded abstention still renders `NO STRONG MARKET` with its rejections.
* Production Neon measurements in §1, §2.1, §5, §6, §8 (read-only; no rows
  written, no identities merged, no model or grading record touched).

## 10. Not verified / blocked

* **Real GitHub Actions run of the fixed workflow**: no `gh`/token in this
  environment, so `workflow_dispatch` could not be triggered and no run log was
  read. The workflow file parses and the wiring tests pass; the failure-reporting
  path is unproven in a real cancelled run.
* **Telegram delivery**: the agent environment still has no
  `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`, so no genuine receipt exists. The
  observable fix is the rendered reply text, verified locally only.
* **A full production discovery cycle** was not executed (it writes lifecycle
  rows and exceeds the 5-minute shell window). The measurements in §2.1 are the
  component timings of the path that was fixed.
* **Football LIVE** evidence is unchanged from the previous report: no tracked
  fixture was in play during this session.
* `AUTONOMOUS_SCHEDULES_ENABLED` could not be read (no API access).
