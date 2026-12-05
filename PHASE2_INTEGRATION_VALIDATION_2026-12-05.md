# Phase 2 Integration Validation — 2026-12-05

Independent verification of the football + basketball prediction, live-monitoring,
grading, learning and Telegram system, produced from a fresh checkout of
`main` after PR #62 was merged. Nothing in this run merges a PR, pushes to
`main`, rewrites history, promotes a model or calibrator, enables a schedule,
or writes destructively to production.

## 1. Repository state (verified, not assumed)

| Item | Value |
| --- | --- |
| Repository | `johndeere77900-cyber/Football-agent-` |
| `main` (remote, `ls-remote` + `fetch`) | `20c56b6882722915627bb1dd035cce93326731e9` |
| Work branch for this run | `feat/phase2-integration-validation` (created from `20c56b6`) |
| PR #63 | open, **not** merged, base `main` @ `20c56b6`, head `84029a1cacc854c729d3ac4a63e3682fecaee8d5`, `mergeable_state: clean`, 4 files, +297/−2 |
| PR #63 CI | run [47470462722](https://github.com/johndeere77900-cyber/Football-agent-/actions/runs/47470462722) — `pull_request`, **success**, 2026-12-05T02:56:55Z |
| PR #62 | closed/merged at `5e4d813`; untouched by this run |
| Autonomous schedules | every scheduled `autonomous.yml` run is `skipped` (gate `vars.AUTONOMOUS_SCHEDULES_ENABLED` is not `true`); last six runs confirm it |

The social state matched the brief exactly, so no divergence report was needed.
The local remote-tracking ref `origin/main` was stale at `262baa3`; the real
remote head confirmed by `git ls-remote` and `git fetch` is `20c56b6`, which is
what the branch was cut from.

PR #63 is still the only place the two pending corrections live:

* `test.yml` gains `push: branches: [main, "jules-*"]` (at `20c56b6`, a push to
  `main` still produces **no** CI run);
* `live_lifecycle.monitor()` refreshes `last_processed_at` on an unchanged poll.

Neither was duplicated here.

## 2. Method and evidence classes

Every statement below is labelled with how it was obtained:

* **static** — code inspection of the named file/function;
* **local** — focused or full local test run on this commit;
* **provider** — a live HTTP response from the real provider endpoint;
* **db-read** — a read-only query against the production Neon branch;
* **db-write** — a production write (none were made in this run);
* **CI** — a GitHub Actions run for an exact SHA.

Environment: Linux sandbox, 2026-12-05 08:02–08:40 UTC. Production Neon:
project `dark-hall-82163232`, production branch `br-long-mountain-b5zwly7k`,
database `neondb`, PostgreSQL 18.7. The
connection credential was used transiently for read-only queries and is not
reproduced anywhere in this repository.

## 3. Production baseline (db-read, 08:12Z)

| Table | Count |
| --- | --- |
| `prediction_snapshots` | 225 |
| `live_match_observations` | 44 |
| `live_match_lifecycle` | 300 |
| `prediction_grading_ledger` | 115 |
| `historical_basketball_games` | 9,607 |
| `historical_fixtures` | 25,128 |
| `model_artifacts` | 6 |
| `model_calibration_versions` | 8 |
| `team_identities` | 5,763 |
| `lifecycle_events` | 1,029 |

Snapshots by context: football 148 PRE_MATCH / **0 LIVE**; basketball 75
PRE_MATCH / 2 LIVE.

Football lifecycle stages: `DISCOVERED` 34, `TRACKED` 35,
`PREMATCH_SNAPSHOT_SAVED` 131, `HISTORICAL_RECORD_UPDATED` 17,
`LIVE` 0, `INPLAY_OBSERVATION_RECORDED` 0, `FINAL_RESULT_PENDING` 0.

**Before/after for this run: identical.** No production row was created,
updated or deleted while validating, so the historical evidence is untouched.

## 4. Part 2 — football LIVE

### 4.1 What the pipeline actually does (static)

`live_providers.espn_soccer_fixtures/espn_soccer_fixture` (scoreboard) →
`live_lifecycle.discover/adopt_live` → `_football_identity` → `_persist_identity`
→ `monitor()` → `_observation_fields/_observation_state_key` →
`lstore.record_observation` → `_inplay_snapshot()` →
`main.predict_fixture()` → `live_model.live_market_probabilities()` →
`quality_gate` → `storage.save_prediction_snapshot(context="LIVE")`.

Checked in detail:

* **Status/clock mapping.** `_espn_status` maps ESPN `state == "in"` to
  `HT / P / ET / 2H / 1H`; `_espn_elapsed_minutes` parses `67'`, `45'+2'`,
  `90'+7'`. The normalised payload carries `fixture.status.{short,long,elapsed}`
  and `retrieved_at`, so the live model is never given an implicit 90 minutes.
* **Clock safety.** `_inplay_snapshot()` refuses (and records
  `inplay_prediction: unsupported_without_match_clock`) when a non-HT in-play
  state has no elapsed minute, so a pre-match view can never be relabelled LIVE.
* **LIVE/PRE_MATCH separation.** The snapshot key is
  `football:<fixture>:LIVE:<kickoff>:<bucket>` with
  `INPLAY_CYCLE_BUCKET_MINUTES` bucketing; PRE_MATCH uses its own
  `football:<fixture>:PRE_MATCH:<kickoff>` key, so a LIVE snapshot cannot
  overwrite the PRE_MATCH row.
* **Live features.** `predict_fixture` sets `is_live` from
  `FOOTBALL_LIVE_STATUSES`, uses only history with `cutoff = kickoff`, and
  `live_model` adds the current score and remaining minutes. No final result and
  no post-kickoff event can enter either view.
* **Terminal / interruption handling.** `classify_non_play` separates
  `finished`, `interrupted` (postponed, cancelled, abandoned, awarded, `SUSP`,
  `INT`) and `scheduled`; only `finished` routes to result verification.
  Covered by `tests/test_live_part3.py::test_postponed_fixture_is_never_classified_as_completed`
  and `test_a_scheduled_fixture_is_not_an_interruption`.
* **Routing.** `provider_registry.supports("espn_soccer", "live", field="score")`
  is **True** (provider `espn_soccer`, lifecycle `live = verified`,
  `live_scoreboard_score = verified`), so football LIVE is genuinely routable —
  the missing evidence is a missing in-play poll, not a closed route.

### 4.2 Real provider evidence (provider)

At 08:10Z the global ESPN soccer scoreboard (`all`) returned 100 events across
all competitions with **0 in the `in` state**; league-scoped checks of
`aus.1, ind.1, bra.1, arg.1, ksa.1, mex.1, usa.1, jpn.1, tur.1, rus.1, por.1`
also returned 0 in-play events. The next tracked-competition kickoff was
Chelsea–Liverpool (fixture `401879213`, league 39) at 12:30Z, four hours after
the verification window.

There is therefore **no genuine in-play football payload available in this
window**, and no synthetic one was written to production to manufacture it.

### 4.3 Acceptance matrix (Part 2 §8)

| Item | Result |
| --- | --- |
| 1. Code-path verification | VERIFIED (static, above) |
| 2. Local runtime verification | VERIFIED — `1036 passed, 8 skipped`; football in-play semantics covered by `test_espn_soccer_in_play_payload_maps_to_canonical_live_state`, `test_in_play_football_fixture_is_adopted_without_prematch_snapshot`, `test_inplay_snapshot_refuses_clockless_live_payload`, `test_football_live_model_scores_extra_time_against_120_minutes` |
| 3. Real provider payload verification | PARTIALLY_VERIFIED (local only) — live scoreboard status/score/clock parsing was verified against a real in-play payload on 2026-12-02 per `provider_registry` provenance; no in-play payload existed in this window |
| 4. Production in-play observation | **UNAVAILABLE** — 0 football rows at `LIVE`/`INPLAY_OBSERVATION_RECORDED`, 0 football live observations in production |
| 5. Production LIVE prediction | **UNAVAILABLE** — 0 football LIVE snapshots |
| 6. Immutable snapshot persistence | **UNAVAILABLE** for LIVE (pre-match persistence VERIFIED, 148 rows) |
| 7. Repeat-poll idempotency | **UNAVAILABLE** for football LIVE (verified for basketball LIVE, snapshots 224/225; code-level guarantee covered by `test_repeated_monitor_polls_of_an_unchanged_fixture_record_one_observation`) |
| 8. Final-result verification | VERIFIED for football PRE_MATCH (17 rows reached `HISTORICAL_RECORD_UPDATED`) |
| 9. Grading | VERIFIED — 65 football ledger rows across 5 markets |
| 10. Historical update | VERIFIED — 17 football lifecycles at `HISTORICAL_RECORD_UPDATED` |

**Classification: IMPLEMENTED + LOCALLY VERIFIED, NOT PRODUCTION VERIFIED.**
The honest blocker is the absence of a tracked fixture in play during the
window. The exact command that closes it is in §12.

## 5. Basketball LIVE — integrity recheck (db-read)

The previously verified NBA lifecycle `basketball:espn_nba:401909450` is intact:

* snapshots `40` (PRE_MATCH, `v3.0.0`, 2026-12-01T10:21:24Z), `224` (LIVE,
  `basketball.live.v1`, 2026-12-05T00:14:59Z), `225` (LIVE,
  `basketball.live.v1`, 2026-12-05T02:36:04Z) — all still present;
* six ledger rows (110–115), one pair per snapshot:
  225 moneyline WON / total_points WON, 224 moneyline LOST / total_points LOST,
  40 moneyline WON / total_points LOST;
* lifecycle stage `HISTORICAL_RECORD_UPDATED`, `prediction_cycle_key =
  basketball:401909450:LIVE:2026-12-05T00:00Z:0`, `last_processed_at`
  2026-12-05T02:41:17Z;
* `historical_basketball_games` = 9,607 (the row written by that run is present).

No new basketball record was created in this run; nothing was regraded.

Note: `espn_nba` live is `partially_verified` and
`supports("espn_nba", "live", field="score")` is **False** by design — the
monitor's promotion path is what produced 224/225 — so basketball LIVE is
production-verified by observation while its registry route stays deliberately
closed.

## 6. Part 3 — Telegram

### 6.1 Transport

`telegram_bot.py` is an intent/operation dispatcher, not a `CommandHandler`
registry: `/start`, `/help` map to help text, and the rest are natural-language
operations resolved by `resolve_operation` / `parse_control_envelope` into
handlers. Handler inventory (static):

`handle_fixtures_op`, `handle_predict_op`, `handle_live_op`,
`handle_accuracy_op`, `handle_model_status_op`, `handle_health_op`,
`handle_provider_status_op`, `handle_data_status_op`, `handle_coverage_op`,
`handle_predictions_op`, `handle_details_op`, `handle_evaluate_op`,
`handle_backtest_op`, `handle_backtest_status_op`, `handle_retrain_op`,
`handle_config_op`, `handle_api_usage_op`, `handle_logs_op`, `handle_errors_op`,
`handle_status_op`, `handle_test_op`.

Both sports are routed (`detect_sport`, `sports_named_in`), PRE_MATCH uses
`_lifecycle_predictions`, LIVE uses `handle_live_op`, which reads only persisted
lifecycle rows and observations (`list_tracked` → stage in
`LIVE`/`INPLAY_OBSERVATION_RECORDED`) and explicitly prints
"No fixture is currently tracked as in play" instead of inferring a score. A
stale PRE_MATCH snapshot therefore cannot be presented as LIVE.

### 6.2 Timezone handling

`time_utils` keeps two concepts apart: kickoff instants are timezone-aware UTC,
and "today"/"tomorrow"/weekday requests are local calendar dates in
`config.PREDICTION_TIMEZONE` (default `Africa/Lagos`), converted to a
half-open UTC interval before querying. `format_fixture_time` prints the local
`%H:%M %Z`; `format_fixture_date` prints the local date; a naive timestamp is
rejected rather than guessed. Local-runtime verification:
`test_kickoff_date_filters_use_prediction_timezone_calendar_date`,
`test_past_kickoff_with_foreign_offset_is_expired_not_selected`,
`test_telegram_scope_passes_local_date_to_prematch`.

### 6.3 Delivery

`TELEGRAM_BOT_TOKEN` / `TELEGRAM_TOKEN` are absent from this environment, and
`TELEGRAM_CHAT_ID` is unset. `.github/workflows/telegram_webhook.yml` reads
`secrets.TELEGRAM_BOT_TOKEN || secrets.TELEGRAM_TOKEN`, `secrets.TELEGRAM_CHAT_ID`
and `secrets.NEON_DATABASE_URL`.

Prior transport evidence exists in Actions: `telegram_webhook.yml`
`workflow_dispatch` runs 47075510808, 47074621596, 47074141132, 47073788527 all
**success** at `262baa3` (2026-12-03). That is evidence that the workflow can
deliver with the production secret, but the secret is not present in this
environment and no message was sent in this run.

**Classification: formatter/handler paths LOCALLY VERIFIED; live delivery
CREDENTIAL_BLOCKED** (missing `TELEGRAM_BOT_TOKEN`). No token was requested,
printed, created or rotated.

## 7. Part 4 — models and learning

| Item | Football | Basketball |
| --- | --- | --- |
| Incumbent | none promoted; `active_model.load_active("football")` → `None`, runtime baseline `config.MODEL_VERSION = v3.0.0` (`FEATURE_VERSION`, `CALIBRATION_VERSION` also `v3.0.0`) | same, `v3.0.0` |
| Candidate artifacts | `football-2026-12-03-3a158a8201`, `football-2026-12-04-7fd5ebc482`, `football-2026-12-04-r2-7fd5ebc482` — all `candidate` | `basketball-2026-12-03-e9828f10bf`, `basketball-2026-12-04-7a1fbbc605`, `basketball-2026-12-04-r2-7a1fbbc605` — all `candidate` |
| Latest holdout metrics | accuracy 0.5167, log loss 1.0438, Brier 0.5996, 24,953 dataset rows, per-competition breakdown present (135/140/2/39/61/78/94/88/1) | accuracy 0.5979, log loss 0.6689, Brier 0.4767, 9,603 dataset rows, league 12 samples 1,435 |
| Selector decision | `no_incumbent` — reason `first model for this sport` | `no_incumbent` — same |
| Calibration | 5 candidate versions (ids 1,2,3,5,7), 259 training samples, `promoted_at NULL` | 3 candidate versions (ids 4,6,8), 210 training samples, `promoted_at NULL` |
| Production samples | 65 graded ledger rows (11W/6L match_result, 14W/3L double chance, 6W/11L BTTS, 6W/1L over/under, 7W/0L team goals) | 50 graded ledger rows (13W/12L moneyline, 12W/13L total points) |
| LIVE production samples | 0 | 2 snapshots / 4 ledger rows |

Selector safeguards confirmed in code and configuration:

* `candidate_comparison.py:671` `minimum = 30`;
* `model_training.py:706` `if metrics["samples"] < 30`;
* `config.MARKET_EVIDENCE_MIN_SAMPLES = 30`,
  `config.MARKET_EVIDENCE_COMPETITION_MIN_SAMPLES = 50` — unchanged in this run.

Nothing was promoted: the 30-sample floor is intact, no candidate is active, and
`active_model` returns `None` for both sports, so the configured `v3.0.0`
pipeline remains the only production path.

Honest reading of the numbers: a 51.7% three-way football hit rate and a 59.8%
basketball hit rate on holdout data are plausible for these markets and are
**not** the 80–90% ambition; they are reported as measured, not as a target
reached. No backtest figure is presented as production or LIVE accuracy.

## 8. Part 5 — persistent intelligence

Existing structures (db-read, populated): `historical_fixtures` 25,128;
`historical_fixture_enrichment` 48,002; `historical_basketball_games` 9,607;
`historical_basketball_team_statistics` 19,152; `historical_basketball_period_scores`
77,656; `historical_basketball_player_statistics` 256,456; `team_identities`
5,763; plus `prediction_snapshots`, `live_match_observations`,
`live_match_lifecycle`, `prediction_grading_ledger`, `lifecycle_events` (1,029
events, 17 event types).

Provenance is carried per record (provider, native id, canonical id,
observation/retrieval timestamps, season, parser version) and
`provider_registry` keeps capability state per (provider, context, field).

Consumption: `main.predict_fixture` resolves canonical team ids
(`team_identity.resolve_canonical_team_id`) and reads team history,
recent form, H2H and league fixtures from storage with a `cutoff` equal to
kickoff, so the production path and the evaluation path see the same
point-in-time evidence. Error analysis is fed by the grading ledger, which is
the only place settlements are written.

Gaps: no player-level football intelligence exists in production (provider does
not supply it here); basketball player rows are populated but are not consumed
by the football model; per-team error attribution is not automated beyond the
per-competition metrics in `model_artifacts.metrics_json`.

## 9. Part 6 — production database and lifecycle

`DISCOVER → ACQUIRE → PRE_MATCH PREDICT → SNAPSHOT → MONITOR → LIVE PREDICT →
VERIFY → GRADE → HISTORICAL UPDATE → EVALUATE → LEARN → CANDIDATE EVALUATION`

| Transition | Football | Basketball |
| --- | --- | --- |
| Discover / identity | VERIFIED (34 DISCOVERED, 35 TRACKED) | VERIFIED (8 rows) |
| PRE_MATCH predict + snapshot | VERIFIED (131 lifecycles, 148 snapshots, `quality_gate = PASS`, `model_inputs_json` present, idempotency key `football:<id>:PRE_MATCH:<kickoff>`) | VERIFIED (52 + 75 snapshots) |
| Monitor | **no production occurrence** | VERIFIED |
| LIVE predict + snapshot | **no production occurrence** | VERIFIED (224, 225) |
| Verify final result | VERIFIED (17) | VERIFIED |
| Grade (idempotent) | VERIFIED (65 rows) | VERIFIED (50 rows) |
| Historical update | VERIFIED (17) | VERIFIED (23) |
| Evaluate / learn | VERIFIED (artifacts 2026-12-03 and 2026-12-04) | VERIFIED |
| Candidate evaluation | VERIFIED (`no_incumbent`, no promotion) | VERIFIED |

Restrictions honoured: no DELETE/TRUNCATE/DROP, no migration, no rebuild, no
bulk regrade, no schedule activation, no model or calibrator promotion. No
production write of any kind was performed in this run, so before and after
counts are equal by construction.

## 10. Provider inventory (Part 7 §3)

Registry (`provider_registry.list_providers`, static) plus live probes (provider):

| Provider | Sport | Role | Capability verified | Evidence | Status |
| --- | --- | --- | --- | --- | --- |
| `espn_soccer` | football | discovery, prematch, live, final result | scoreboard fixtures, in-play status/score/clock, finished result | `GET site.web.api.espn.com/.../soccer/all/scoreboard?dates=20261205` → 200, 100 events | VERIFIED (live payload observed 2026-12-02; none in window) |
| `espn_nba` | basketball | discovery, prematch, live, final result | scoreboard, per-game summary, quarter/clock/score | `.../basketball/nba/scoreboard` → 200; live snapshots 224/225 | VERIFIED discovery/prematch/final; LIVE **PARTIALLY_VERIFIED** (route intentionally closed) |
| `fotmob` | football | discovery, prematch, live, final result (adapter present) | none this run | `GET fotmob.com/api/data/matches` → **401** | ACCESS_DENIED / CREDENTIAL_BLOCKED at the edge; preserved, not retired |
| `sofascore` | football | — | no adapter in the repository | `GET api.sofascore.com/.../events/live` → **403** | UNAVAILABLE (no adapter, endpoint blocked) |
| `openligadb` | football | historical | match list JSON | `GET api.openligadb.de/getmatchdata/bl1/2026` → 200 JSON | HISTORICAL_ONLY, VERIFIED |
| `openfootball` | football | historical | season JSON | `GET raw.githubusercontent.com/openfootball/.../en.1.json` → 200 | HISTORICAL_ONLY, VERIFIED |
| `football_data_csv` | football | historical | CSV season file | `GET football-data.co.uk/mmz4281/2627/E0.csv` → 200 CSV | HISTORICAL_ONLY, VERIFIED |
| `fbref_soccerdata` | football | historical enrichment | — | `GET fbref.com/en/comps/9/...` → **403** | ACCESS_DENIED from this host; HISTORICAL_ONLY |
| `understat` | football | historical enrichment | — | `GET understat.com/main/getPlayersStats/` → HTML challenge page, no data | UNAVAILABLE (LICENSE/ACCESS blocked at the edge); preserved |
| `statsbomb` (open data) | football | historical | event/match JSON | `GET raw.githubusercontent.com/statsbomb/open-data/.../matches/11/1.json` → 200 | HISTORICAL_ONLY, VERIFIED |
| `the_odds_api` | football/basketball | market odds | none (no key) | `GET api.the-odds-api.com/v4/sports/` → **401** | CREDENTIAL_BLOCKED |
| API-Football / football-data.org API / API-Basketball | — | retired from active operations | — | `provider_retirement` policy, unchanged | RETIRED_FROM_ACTIVE_OPERATIONS |

A provider is never classified unavailable as a whole merely because one
endpoint is blocked; the table separates the routed capability from the blocked
one.

## 11. Verification matrix (Part 7 §2)

| # | Capability | Football | Basketball |
| --- | --- | --- | --- |
| 1 | Fixture discovery | VERIFIED | VERIFIED |
| 2 | Historical + current acquisition | VERIFIED | VERIFIED |
| 3 | Provider reconciliation / provenance | VERIFIED | VERIFIED |
| 4 | Kickoff date & timezone | VERIFIED (local-day → UTC interval, tests) | VERIFIED |
| 5 | PRE_MATCH prediction | VERIFIED | VERIFIED |
| 6 | Immutable PRE_MATCH snapshot | VERIFIED | VERIFIED |
| 7 | Genuine in-play acquisition | **UNAVAILABLE in window** | VERIFIED |
| 8 | LIVE prediction | **UNAVAILABLE in window** | VERIFIED (2) |
| 9 | Immutable LIVE snapshot | **UNAVAILABLE in window** | VERIFIED (224, 225) |
| 10 | Repeated monitoring / idempotency | **UNAVAILABLE in window** (code + local test verified) | VERIFIED |
| 11 | Suspended/postponed/abandoned | locally VERIFIED (policy + tests) | locally VERIFIED |
| 12 | Verified final result | VERIFIED | VERIFIED |
| 13 | FT/AET/PEN settlement | locally VERIFIED (`historical_match_policy`, 90-minute settlement) | n/a |
| 14 | FT/AOT settlement | n/a | locally VERIFIED (OT scored on regulation rate) |
| 15 | Conflict-aware verification | locally VERIFIED (independent-provider disagreement blocks grading) | same |
| 16 | Idempotent grading | VERIFIED (65 rows, no duplicates) | VERIFIED (50 rows) |
| 17 | Historical record update | VERIFIED (17) | VERIFIED (23) |
| 18 | Performance evaluation | VERIFIED (by competition/market) | VERIFIED |
| 19 | Model training / candidates | VERIFIED (3 candidates) | VERIFIED (3) |
| 20 | Promotion safeguards | VERIFIED (floor 30/50 intact, nothing promoted) | same |
| 21 | Persistent intelligence | PARTIALLY VERIFIED (no player-level football data) | PARTIALLY VERIFIED |
| 22 | Telegram command handling | locally VERIFIED | locally VERIFIED |
| 23 | Actual Telegram delivery | CREDENTIAL_BLOCKED | CREDENTIAL_BLOCKED |
| 24 | Provider/application diagnostics | VERIFIED (`diagnostics`, `capabilities_snapshot`, `event_metrics`) | VERIFIED |
| 25 | Recovery / scheduling readiness | IMPLEMENTED, schedules OFF (gate closed) | same |

## 12. Exact next verification (blocked items)

**Football LIVE.** The next tracked-competition kickoff after this window is
Chelsea–Liverpool, fixture `401879213`, league 39, 2026-12-05T12:30Z; its
lifecycle `football:espn_soccer:401879213` already sits at
`PREMATCH_SNAPSHOT_SAVED` with a PRE_MATCH snapshot, so it will be polled by the
monitor without any setup. Once it is in play:

```bash
python main.py --autonomous live      # adopts untracked in-play fixtures, then monitors
python main.py --autonomous verify-results
python main.py --autonomous grade
```

Record from production, immediately before and after: `prediction_snapshots`
count and rows for `fixture_id = 401879213` with `prediction_context = 'LIVE'`;
`live_match_observations` rows with `lifecycle_context = 'live'`;
`live_match_lifecycle.stage`; the second poll's effect (no duplicate snapshot
for an unchanged bucket). Football LIVE becomes PRODUCTION VERIFIED only when
that snapshot exists with `is_live = true` in `model_inputs_json`.

**Telegram.** Set `TELEGRAM_BOT_TOKEN` (bot token) and `TELEGRAM_CHAT_ID`
(user/chat id) as repository secrets — the workflow already reads both — then
dispatch `telegram_webhook.yml` and confirm a real inbound command produces one
outbound message. No token should ever be pasted into a PR, commit or report.

## 13. Phase 2 completion decision

**Phase 2 is NOT complete.**

* VERIFIED COMPLETE: discovery, historical acquisition, PRE_MATCH prediction and
  snapshots, result verification, grading, historical updates, model evaluation
  and candidate generation, basketball LIVE end-to-end, provider diagnostics,
  timezone-correct Telegram formatting.
* IMPLEMENTED BUT NOT PRODUCTION VERIFIED: football LIVE monitoring and LIVE
  prediction (blocked by fixture timing, not by a code defect).
* PARTIALLY VERIFIED: football live provider payload parsing (real payload
  observed 2026-12-02 only), persistent intelligence (no player-level football
  data; per-team error attribution not automated).
* BLOCKED: Telegram end-to-end delivery (missing bot token), Odds API
  (no key), FotMob/SofaScore/Understat/FBref access from this host.
* NOT IMPLEMENTED: nothing in the Parts 1–7 scope was found absent from the
  application code; the remaining work is evidence collection, not features.

No safeguard was weakened to reach this conclusion: the 30-sample floor stands,
no model or calibrator was promoted, no schedule was enabled, and no production
data was deleted, rebuilt or bulk-regraded.

## 14. Checks actually run in this run

| Check | Result |
| --- | --- |
| `pytest tests/test_live_part3.py tests/test_live_pipeline_lifecycle.py tests/test_capability_verification_audit.py tests/test_efficiency_and_telegram.py` | 91 passed |
| `pytest tests -q -n 4 --dist loadfile -p no:seleniumbase --timeout=240` | **1036 passed, 8 skipped** (2:09) |
| Production Neon read-only inventory | succeeded (counts in §3) |
| Provider probes | recorded in §10 |
| GitHub Actions for PR #63 head `84029a1` | success (run 47470462722) |

Not run: any production write, any PR merge, any schedule dispatch, any model
promotion, and any report-affecting change to application logic. This PR adds
this document only.

## 15. Re-verification at 08:36Z (continuation of the same run)

The sandbox was re-created and every checkpoint above was re-checked before
anything else was done, so none of the earlier evidence is being carried on
trust.

| Checkpoint | 08:36Z result |
| --- | --- |
| Remote `main` | `20c56b6882722915627bb1dd035cce93326731e9` — unchanged |
| `feat/phase2-integration-validation` | `135c6d68b4a235025841ef050c1d283ea57a1097` — the commit holding this document |
| PR #63 | open, unmerged, `mergeable_state: clean`, head `84029a1cacc854c729d3ac4a63e3682fecaee8d5`, base `20c56b6` — unchanged |
| PR for this branch | none (`GET /pulls?head=…feat/phase2-integration-validation` returns `[]`) |
| GitHub Actions for this branch | `total_count: 0` — no run exists for `135c6d6` |
| Fixture `401879213` (Chelsea–Liverpool) | `STATUS_SCHEDULED`, kickoff 7:30 AM EST (12:30Z); in-play events in the league-39 scoreboard: 0 |

### Production re-query (read-only, no writes)

| Table | Count at 08:10Z (§3) | Count at 08:36Z |
| --- | --- | --- |
| `prediction_snapshots` | 225 | 225 |
| `live_match_observations` | 44 | 44 |
| `live_match_lifecycle` | 300 | 300 |
| `prediction_grading_ledger` | 115 | 115 |
| `historical_basketball_games` | 9,607 | 9,607 |
| `historical_fixtures` | 25,128 | 25,128 |
| `model_artifacts` | 6 | 6 |
| `model_calibration_versions` | 8 | 8 |
| promoted calibrators (`promoted_at IS NOT NULL`) | 0 | 0 |

Football snapshots are still 148 PRE_MATCH and 0 LIVE; live observations are
still 4 `lifecycle_context = 'live'` (the NBA fixture) and 40 `final_result`.
The identical counts are the evidence that this assignment performed **no**
production write: the only production interaction was `SELECT`.

### Why CI has not run for this commit

`.github/workflows/test.yml` at `20c56b6` triggers on `pull_request` and on
`push` to `jules-*` branches only. A push to `feat/*` therefore creates no run;
a run appears only once a pull request is opened for the branch. The earlier
successful run (47470462722, 2026-12-05T02:56:55Z) belongs to PR #63's head
`84029a1`, not to this commit, and is reported as such.

### Remaining blockers, restated

1. **PR creation** — no GitHub write credential is available in this sandbox
   (`gh` is absent, no `GH_TOKEN`/`GITHUB_TOKEN`, unauthenticated
   `POST /pulls` returns 401). The branch is pushed and the compare URL is in
   the handoff; opening the PR then triggers CI on `135c6d6`.
2. **Football LIVE** — the tracked fixture is still pre-kickoff at this
   timestamp. The command sequence in §12 is unchanged and needs no setup.
3. **Telegram** — `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are still absent;
   delivery remains CREDENTIAL_BLOCKED, not failed.
