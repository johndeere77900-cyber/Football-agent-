# Part 3 — Genuine LIVE prediction, monitoring, verification and grading

Date: 2026-12-04
Branch: `fix/provider-independent-acquisition`
Starting HEAD: `4780a7c7f56580dfe8ce1aaf5045e78235aac272`
Main base: `262baa393885a3fd263cd68f8f91843f0a67a1a6`
Repository: https://github.com/johndeere77900-cyber/Football-agent-
Pull request: https://github.com/johndeere77900-cyber/Football-agent-/pull/62

Verification labels used in this document:

* **Production verified** — executed against the production Neon database and
  the real provider endpoints during this audit.
* **Local runtime verified** — executed through the real production code path
  against a throwaway SQLite database with genuine provider/model inputs.
* **Isolated validation only** — deterministic tests with mocked provider
  responses; proves logic, not live capability.
* **Unverified / Blocked** — no evidence exists yet.

---

## 1. What was already implemented before this charge

The lifecycle, snapshot persistence, verification and grading plumbing already
existed on the branch (`live_lifecycle.py`, `lifecycle_storage.py`,
`live_providers.py`, `live_model.py`, `basketball_model.predict_live_game`).
It had never been exercised against a genuinely in-play fixture: the production
database held **0 live observations** and **0 LIVE snapshots**.

This charge audited that machinery against real provider behaviour, closed four
concrete defects, and produced the evidence that was missing.

---

## 2. Provider capability matrix (measured, not assumed)

Probe script: `.api_cache/part3_provider_probe.py` (gitignored, read-only).
Raw evidence: `.api_cache/part3_provider_evidence.json`.
Probed at `2026-12-04T13:0xZ` from this host.

| Source | Discovery | Status | Score | Clock/period | Events | Detailed stats | Lineups | Live prediction inputs | Final result |
|---|---|---|---|---|---|---|---|---|---|
| ESPN Soccer (`site.api.espn.com`) | HTTP 403 on this host | — | — | — | — | — | — | — | — |
| ESPN Soccer (`site.web.api.espn.com`, same schema, unauthenticated) | **200** | **verified** (`state`, `STATUS_*`) | **verified** (competitors) | **verified** (`displayClock`, `period`) | via summary **200** (`commentary`) | via summary **200** (possession, shots, shots on target, corners, cards, passes, tackles) | via summary **200** (`rosters` present) | scoreboard status+score+clock parsed to canonical `1H/HT/2H/ET/BT/P` | **verified** (`FT/AET/PEN`) |
| FotMob (`/api/data/matches`, `/api/data/matchDetails`) | **HTTP 401** | blocked | blocked | blocked | blocked | blocked | blocked | blocked | blocked |
| SofaScore (`api.sofascore.com`) | **HTTP 403** | blocked | blocked | blocked | blocked | blocked | blocked | blocked | blocked |
| Football-Data.org (`api.football-data.org/v4`) | **HTTP 403** (no key) | blocked | blocked | blocked | blocked | blocked | blocked | blocked | blocked |
| ESPN NBA (`site.web.api.espn.com/apis/site/v2/sports/basketball/nba`) | **200** | **verified** | **verified** | **verified** (`displayClock`, `period`) | not published on scoreboard | not published on scoreboard | not published on scoreboard | quarter+clock+score from scoreboard | **verified** (`FT/AOT`) |
| ESPN NBA team schedule (`/teams/{id}/schedule`) | **200** (22 completed games for team 13, season 2027) | — | — | — | — | — | — | point-in-time scoring averages derived only from games strictly before kickoff | — |
| API-Football / API-Basketball | retired from active acquisition (no credential configured) | — | — | — | — | — | — | — | — |
| openfootball / openligadb / football-data CSV / FBref | historical only | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |

Notes that matter:

* The canonical ESPN host answers **403** from this network while the documented
  fallback host serves the identical document. Both are unauthenticated public
  ESPN endpoints; no access control is bypassed, and each payload records the
  host that actually served it.
* The ESPN soccer **summary** endpoint publishes a full in-play boxscore,
  commentary and rosters (observed for event 401930044 on 2026-12-02 and again
  for 401878749 on 2026-12-04). The lifecycle only requests it after
  `live_detailed_statistics` is promoted, which requires an **in-play** summary
  response; that was not captured in this window, so live statistics and the
  event timeline remain **UNVERIFIED** and are never claimed.
* FotMob, SofaScore and Football-Data.org stay preserved in the registry with
  their adapters and mappings intact, marked blocked. They are never probed for
  a capability promotion.

---

## 3. Defects found and fixed

### 3.1 Repeated polling created duplicate observations

`monitor()` keyed each observation on the wall-clock minute
(`<lifecycle>|live|YYYY-MM-DDTHH:MM`), so polling the same unchanged fixture in
two different minutes stored two identical observations and two lifecycle
events.

**Fix:** observations are content-addressed on the observed state
(`status`, `score`, `clock`, `period`) via `_observation_state_key()`. A new
minute with the same state no longer creates a row; a real change (goal,
status, minute) does. `record_observation()` now returns `recorded: bool`
(`INSERT … ON CONFLICT DO NOTHING` row count), so the monitor counts and logs
only genuine new state.

**Verified:** `test_repeated_monitor_polls_of_an_unchanged_fixture_record_one_observation`
and `test_duplicate_observation_is_not_recorded_again` (Isolated validation).

### 3.2 A terminal status waited for the post-kickoff timeout

When a provider reported `FT`/`AOT`, `monitor()` discarded the payload and only
moved the fixture to `FINAL_RESULT_PENDING` three hours after kickoff.

**Fix:** a directly observed terminal status advances the fixture immediately and
records `live_monitoring_completed`. A postponed/abandoned/cancelled/suspended
status records `live_monitoring_interrupted` and is **never** classified as a
finished match.

**Verified:** both branches in tests, plus **Production verified** below.

### 3.3 Basketball LIVE could never leave `PARTIALLY_VERIFIED`

`espn_nba` declares live `PARTIALLY_VERIFIED` because no in-play NBA game had
ever been observed; the registry (correctly) refuses to route a partially
verified field, but nothing could ever promote it, so basketball LIVE was
permanently closed.

**Fix:** while the live route is closed for a `PARTIALLY_VERIFIED` provider,
`monitor()` polls the tracked fixture. A **genuine, fresh, in-play** payload
promotes exactly the fields it proves (`status`, `score`, `clock`) through
`provider_registry.record_capability_verification()`, which writes the evidence,
the actor (`live_monitor`) and the audit event id. A pre-match payload, a stale
payload, or a payload missing a field promotes nothing, and an `UNAVAILABLE`
provider is never probed.

**Verified:** three tests (promotion on in-play, no promotion on `NS`, no
promotion on stale). The production promotion itself still requires a real
in-play NBA game — see Blockers.

### 3.4 Cross-provider result disagreement could not be represented

Verification recorded a single provider's scores with no statement about
independent confirmation, and there was no path to preserve a disagreement.

**Fix:**

* Every verified result now carries `result_confirmation`
  (`single_source` / `independent_source_available`, the providers checked, and
  the reason).
* `_result_conflict()` matches another provider's final result by **canonical
  fixture identity and kickoff** (provider-native ids are never compared across
  namespaces). A differing final score preserves the disagreement:
  `result_conflict_preserved` event, `error_state = result_conflict`, the row
  stays in `FINAL_RESULT_PENDING`, and it is never graded.
* `lifecycle_storage.find_final_result_conflicts()` implements the lookup.

**Verified:** disagreement blocks verification, agreement allows it
(Isolated validation). In production the path is dormant because exactly one
provider is routable per sport — recorded honestly as `single_source`.

### 3.5 Telegram had no live/result/grading surface

New `live` operation (`/live`, "live scores", "in play", "current score",
"final results", "grading"):
in-play tracked fixtures with the persisted status/score/clock from the newest
in-play observation, the latest immutable LIVE snapshot and its strongest market,
then recent verified results with their final score and settlement tally.
If nothing is in play it says so; a missing observation is reported as
unavailable rather than inferred. `handle_live_op()` contacts no provider.

**Verified:** component tests plus **Production verified** output in §5.

---

## 4. Production evidence

Method: `--autonomous live` / `verify-results` were executed as **bounded,
controlled calls** (`monitor(limit=4)`, `verify_results(limit=10)`) against the
production Neon database, using the real ESPN endpoints. No schema change, no
migration, no table rewrite, no backfill, no deleting or updating of existing
grading rows.

Before:

```
lifecycle: football PREMATCH_SNAPSHOT_SAVED 138, basketball PREMATCH_SNAPSHOT_SAVED 56
observations: football final_result 10, basketball final_result 19  (0 live)
grading ledger: 68 rows
snapshots: PRE_MATCH 148 football / 75 basketball (0 LIVE)
```

### 4.1 Terminal status detection (Production verified)

`monitor(limit=4)` on the four oldest tracked fixtures — all genuinely finished
matches from 2026-12-03/04:

```json
{"stage": "live", "considered": 4, "live_observations": 0, "inplay_snapshots": 0,
 "finished_detected": 4, "interrupted_detected": 0, "live_capabilities_promoted": 0}
```

Stage moves: `football PREMATCH_SNAPSHOT_SAVED 138 -> 137`,
`football FINAL_RESULT_PENDING 0 -> 1`,
`basketball PREMATCH_SNAPSHOT_SAVED 56 -> 53`,
`basketball FINAL_RESULT_PENDING 0 -> 3`.

Each recorded a `live_monitoring_completed` event with the provider's own
terminal status (`FT`).

### 4.2 Final-result verification and grading (Production verified)

`verify_results(limit=10)`:

```json
{"stage": "verify-results", "considered": 10, "verified": 4, "graded_rows": 4,
 "persisted": 4, "deferred": 6, "deferred_in_play": 6}
```

Real provider results stored as durable `final_result` observations, each with
`result_confirmation: {"confirmation": "single_source", "primary_provider":
"espn_nba"|"espn_soccer", "independent_providers": [],
"reason": "no_second_provider_is_routable_for_this_fixture"}` and the provider's
final score:

* `football:espn_soccer:401878749` (Tottenham Hotspur vs Fulham) — FT 1-1
* `basketball:espn_nba:401910086` — FT 125-121
* `basketball:espn_nba:401910087` — FT 104-116
* `basketball:espn_nba:401910089` — FT 118-109

Newly graded markets (append-only ledger, `graded_at` within the run):

```
basketball moneyline   WON 2, LOST 1
basketball total_points WON 2, LOST 1
football  match_result  LOST 1
football  double_chance WON 1
football  btts          LOST 1
football  over_under    WON 1
football  team_goals    WON 1
```

Ledger: **68 -> 79 rows**. Observations: **29 -> 33** (`final_result`, no `live`).
Lifecycle: `HISTORICAL_RECORD_UPDATED` football 10 -> 11, basketball 19 -> 22.

This is also the first production grading of `over_under` and `team_goals`
football markets — previously only match_result/double_chance/btts appeared in
the settled cohort.

### 4.3 Grading idempotency (Production verified)

Second `verify_results(limit=10)` immediately afterwards:

```json
{"considered": 10, "verified": 0, "graded_rows": 0, "persisted": 0, "deferred": 10}
```

Then `grade(limit=10)`: `{"considered": 0, "graded": 0}`. Ledger stayed at
**79**, observations at **33**, stages unchanged. Repeated runs create no
duplicate settled rows and rewrite nothing.

### 4.4 Evaluation integration (Production verified, read-only)

`lifecycle_storage.get_graded_samples()` now returns **11 football** (was 10) and
**22 basketball** (was 19) PRE_MATCH samples; LIVE samples are **0** because no
LIVE snapshot exists yet. The two contexts are selected separately
(`context="PRE_MATCH"` is the learning default), so no LIVE result can leak into
PRE_MATCH evaluation or vice versa. The 30-settled-example market-evidence floor
is unchanged (`MARKET_EVIDENCE_MIN_SAMPLES = 30`).

### 4.5 Telegram surface (Production verified, formatter only)

`handle_live_op()` executed against the production database:

```
🟢 LIVE MATCH STATUS
⚽ Football in play: 0
🏀 Basketball in play: 0
No fixture is currently tracked as in play.

🏁 Recent verified results and grading:
⚽ Coventry City vs Ipswich Town — FT 2-0 — 1 LOST, 2 WON
⚽ Real Sociedad vs Real Madrid — FT 0-4 — 1 LOST, 2 WON
⚽ Chelsea vs Crystal Palace — FT 2-1 — 3 WON
🏀 Cleveland Cavaliers vs Indiana Pacers — FT 107-124 — 1 LOST, 1 WON
🏀 Philadelphia 76ers vs Memphis Grizzlies — FT 103-97 — 2 LOST
🏀 Miami Heat vs Atlanta Hawks — FT 105-100 — 1 LOST, 1 WON
```

### 4.6 Neon changes

**None.** No DDL, no migration, no column/index/constraint change, no row
deleted or updated in `prediction_snapshots` or `prediction_grading_ledger`.
The run only appended: 4 `final_result` observations, 4 `live_monitoring_completed`
events, 4 `result_retrieved` / `result_verified` / `prediction_graded` events,
11 grading-ledger rows, and lifecycle `stage`/`last_processed_at` transitions on
the four processed rows.

---

## 5. LIVE prediction: isolated validation

Production LIVE requires a fixture that is genuinely in play during a polling
cycle. None of the configured competitions had one inside this audit window:
at 12:52 UTC the ESPN soccer scoreboards listed only scheduled fixtures for
later in the day, and the NBA scoreboard listed finished games.

To validate the actual code path with genuine inputs (and without touching
production), `.api_cache/part3_isolated_live.py` runs against a throwaway SQLite
database using:

* pre-match expected goals/points from the **registered production model's**
  stored PRE_MATCH snapshot for the same fixture,
* the **provider's own half-time score** (soccer summary linescores; NBA summary
  linescores),
* the **provider's verified final score** for settlement.

### Football (Local runtime verified, inputs genuine)

Tottenham Hotspur vs Fulham, pre-match xG 1.09 / 0.98, half-time 1-1, HT clock:

```
match_result  home 0.278 | draw 0.481 | away 0.241
btts          yes 1.000
over_2_5      0.632
minutes_remaining_estimate 45
snapshot ids: first 1, repeat 1 -> equal, LIVE snapshot count 1
grading: before {} -> after {WON: 4} -> after repeat {WON: 4}
```

### Basketball (Local runtime verified, inputs genuine)

Cleveland Cavaliers vs Indiana Pacers, pre-match expected points 120.7 / 113.8,
half-time 51-62, period 2 0:00:

```
moneyline   home 0.176 | away 0.824
total_points line 224.5, expected total 215.3, over 0.193 | under 0.807
snapshot ids: first 2, repeat 2 -> equal, LIVE snapshot count 1
grading: before {} -> after {LOST: 2} -> after repeat {LOST: 2}
```

Settlement is correct against the real final score (125-121 home win; total 246
over 224.5): the picked away moneyline lost and the picked under lost.

Both runs prove: a LIVE prediction is conditioned on the current score and the
remaining clock, a repeated persistence of the same decision state is
idempotent (one immutable snapshot, same id), and grading a LIVE snapshot
against a verified result works and is idempotent.

They do **not** prove production LIVE acquisition, because the observation was
not captured by the running pipeline during a live match.

---

## 6. Status of each acceptance criterion

| Requirement | Status |
|---|---|
| Live capabilities of preserved providers accurately established | **Production verified** (matrix §2) |
| Genuine in-play observations acquired where access permits | **Blocked** — no configured fixture was in play during the window; ESPN live routing is verified and will record them |
| Lifecycle processes in-play observations without duplication | Isolated validation (content-keyed dedupe, 3 tests) |
| LIVE prediction uses genuine eligible in-play inputs | **Local runtime verified** with real provider + model inputs; **production UNVERIFIED** |
| LIVE snapshots immutable and correctly versioned | Local runtime verified (unique idempotency key, no overwrite); production `LIVE snapshots = 0` |
| Final results independently verified | **Production verified** (4 real results) with explicit `single_source` provenance; true multi-provider cross-check dormant |
| Supported markets graded correctly and idempotently | **Production verified** (7 market kinds, 68 -> 79 rows, repeat run 0 changes) |
| New grades feed performance evaluation | **Production verified** (football 10 -> 11, basketball 19 -> 22 graded samples) |
| PRE_MATCH and LIVE kept separate | Verified (separate `prediction_context`, separate evaluation query) |
| Unavailable capabilities have evidence-backed blockers | Verified (FotMob 401, SofaScore 403, Football-Data.org 403, canonical ESPN host 403) |

### Explicit blockers

1. **Production LIVE prediction is UNVERIFIED.** No configured football or
   basketball fixture was in play while this audit ran. The next genuine window
   is the European football slate later on 2026-12-04 (~19:00 UTC) and the NBA
   slate after ~00:00 UTC on 2026-12-05. Running
   `python main.py --autonomous live` during those windows is what will produce
   the first real LIVE observation, LIVE snapshot and LIVE grading.
2. **Basketball LIVE routing is closed until a real in-play NBA payload is
   observed.** This is by design: the registry refuses a `PARTIALLY_VERIFIED`
   field, and the monitor now promotes it only from genuine in-play evidence.
3. **Live detailed statistics and the event timeline remain UNVERIFIED.** The
   summary endpoint demonstrably serves them (possession, shots, corners, cards,
   commentary, rosters), but promotion needs an in-play summary response.
4. **No independent second provider can confirm a result.** FotMob (401),
   SofaScore (403) and Football-Data.org (403) are all blocked, so every result
   is honestly labelled `single_source`.
5. **Telegram delivery is credential-blocked.** `TELEGRAM_BOT_TOKEN` and
   `TELEGRAM_CHAT_ID` are not configured in this environment, so no message can
   be sent. The command routing and formatter are verified against production
   data; delivery itself is untested.
6. **No LIVE training dataset exists.** Both candidates were trained on
   PRE_MATCH rows only and their feature schemas have no in-play inputs
   (`expected_goals`, attack/defence rates, ELO). LIVE predictions therefore use
   `live_model` (football) and `basketball_model.predict_live_game`
   (basketball) conditioned on the registered pre-match model output. No
   PRE_MATCH metric is presented as LIVE accuracy.
7. **PR #62 description is still empty.** `gh` is absent and no GitHub token or
   integration is available in this environment, so the description cannot be
   written through the API. `cloud_git push` does work.

---

## 7. Model safety

Unchanged by this charge:

* `football-2026-12-04-r2-7fd5ebc482` — `status = candidate`
* `basketball-2026-12-04-r2-7a1fbbc605` — `status = candidate`
* No model or calibrator was promoted; no production schedule was enabled.
* The three rejected calibrator candidates remain `candidate` and inactive.

`model_artifacts` still holds 6 rows and `model_calibration_versions` 8 rows, all
`candidate`.

---

## 8. Tests

```
env -u REQUIRE_NEON -u NEON_DATABASE_URL -u API_FOOTBALL_KEY -u API_BASKETBALL_KEY \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/
1002 passed, 8 skipped in 236.54s
```

New module `tests/test_live_part3.py` (14 tests): observation state key, duplicate
observation suppression, repeated-poll dedupe, terminal routing, postponed not
completed, capability promotion from genuine in-play payload, no promotion from
`NS` or stale payload, single-source confirmation, disagreement blocking
verification, agreement allowing it, Telegram live status/score/prediction,
empty-state message, grading tally.

---

## 9. Paste-ready PR body

### Title

Live prediction lifecycle: provider capability audit, in-play monitoring, verified results and idempotent grading

### Body

```markdown
## Summary

This PR makes the provider-independent acquisition pipeline operate end to end:
historical enrichment, trained candidate models, and now a genuine live
prediction lifecycle with verified results and idempotent grading. Nothing is
promoted and no production schedule is enabled.

## Part 1 — Provider-independent acquisition

* All acquisition routes through the evidence-backed provider registry; a
  provider's registry entry alone never routes a field.
* Preserved providers: ESPN Soccer, ESPN NBA, FotMob, SofaScore, Football-Data.org,
  openfootball, openligadb, Football-Data CSV, FBref.
  - FotMob: HTTP 401 (access-blocked, never bypassed), preserved but unroutable.
  - SofaScore: HTTP 403, preserved but unroutable.
  - Football-Data.org: HTTP 403 without a credential, preserved but unroutable.
  - ESPN canonical host: HTTP 403 from this network; the identical unauthenticated
    fallback host serves the document and the served host is recorded per payload.
* Fixture identity is namespaced per provider; provider-native ids are never
  reused across providers.

## Part 2 — Genuine candidate models and measured comparison

* Football candidate `football-2026-12-04-r2-7fd5ebc482` (24,953 rows; validation
  log loss 1.0438, holdout 1.0698).
* Basketball candidate `basketball-2026-12-04-r2-7a1fbbc605` (9,603 games;
  validation 0.6689, holdout 0.7141).
* Head-to-head against the deployed engine on identical fixtures: football
  accuracy 0.5367 vs 0.4865, log loss 1.0071 vs 1.0372 (paired ΔLL −0.0301,
  95% CI [−0.0675, +0.0088], not significant); basketball 0.6310 vs 0.6595
  accuracy, log loss 0.6443 vs 0.6357 (paired ΔLL +0.0085, CI [−0.0091, +0.0273]).
* Walk-forward: football BSS +0.0880 (n=9,070), basketball +0.0682 (n=3,829);
  every fold beat the baseline.
* Calibrators were fitted and **rejected**: independent-test log loss worsened
  for both sports. They stay registered as `candidate` and inactive.
* Weak competitions 1/2/3 are excluded from the football artefact by a measured
  eligibility gate; competition 5 stays eligible at the threshold and is flagged
  borderline with its measured 1.415 log loss.

## Part 3 — Genuine LIVE prediction, monitoring, verification, grading

### Defects fixed

1. Repeated polling created duplicate observations (minute-keyed) — observations
   are now content-addressed on `status/score/clock/period`, and
   `record_observation` reports whether a row was actually inserted.
2. A terminal provider status only routed to verification three hours after
   kickoff — it now routes immediately; postponed/abandoned/suspended statuses are
   recorded as interrupted and never as completed.
3. Basketball LIVE could never leave `PARTIALLY_VERIFIED` — a genuine fresh
   in-play payload now promotes exactly the fields it proves, with audited
   evidence; a pre-match or stale payload promotes nothing.
4. Cross-provider result disagreement could not be represented — results now
   carry `result_confirmation`, and a different final score from an independent
   provider (matched on canonical identity, never a borrowed provider id) marks
   the result unresolved and blocks grading.
5. Telegram had no live surface — new `/live` command reports in-play status,
   score/clock from persisted observations, the latest LIVE prediction and recent
   verified results with settlement tallies.

### Production evidence (real providers, real Neon database)

* `monitor` detected 4 genuine terminal statuses (`FT`) and routed them to
  `FINAL_RESULT_PENDING` immediately.
* `verify_results` verified 4 real results (Tottenham 1-1 Fulham; NBA 125-121,
  104-116, 118-109), graded each snapshot once and persisted the historical
  record: lifecycle `HISTORICAL_RECORD_UPDATED` 29 -> 33, grading ledger
  68 -> 79 rows, including the first production `over_under` and `team_goals`
  football settlements.
* Re-running `verify_results` and `grade` produced **0** new rows — grading is
  idempotent.
* Evaluation integration: graded PRE_MATCH samples 10 -> 11 (football) and
  19 -> 22 (basketball); LIVE samples remain 0 and are selected separately.

### Isolated validation of the LIVE path

With genuine inputs (registered model PRE_MATCH expected goals/points, provider
half-time scores, provider final scores) in a throwaway database:

* football LIVE at HT 1-1: draw 0.481, BTTS yes 1.000, over 2.5 0.632; snapshot
  idempotent; 4 markets graded WON.
* basketball LIVE at half 51-62: away 0.824, under 224.5 0.807; snapshot
  idempotent; 2 markets graded LOST against the real 125-121 / 246 total.

### Blockers

* Production LIVE prediction is **UNVERIFIED**: no configured fixture was in play
  during the audit window. The code path is verified with real inputs off-line;
  the first genuine in-play observation must still be captured.
* Basketball live routing stays closed until a real in-play NBA payload is
  observed (by design).
* Live detailed statistics and the event timeline remain UNVERIFIED although the
  summary endpoint demonstrably publishes them.
* Only one provider is routable per sport, so every result is labelled
  `single_source`; true multi-provider cross-checking is implemented but dormant.
* Telegram credentials are absent, so delivery is untested (formatting is).
* No LIVE training dataset exists, so the candidates' PRE_MATCH metrics are
  never presented as LIVE accuracy.

### Safety

* Candidates and calibrators remain `candidate`; nothing promoted.
* No schema change, migration, backfill, re-grade, truncation or deletion.
* Existing snapshots and grading rows are immutable and untouched.
* PRE_MATCH and LIVE contexts remain separate.
```
