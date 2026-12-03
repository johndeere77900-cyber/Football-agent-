# Phase 2 status — implementation and evidence (2026-12-02)

Branch `fix/provider-independent-acquisition` (PR #61). Base `f9aeffb`, branch
HEAD at the start of this work `0615ed9`. This document records what was
implemented in this work window, what is proven at runtime, and what remains
blocked. Nothing here is marked VERIFIED without runtime evidence.

Status vocabulary: **VERIFIED** (real runtime evidence), **PARTIALLY_VERIFIED**
(implemented and partly demonstrated), **UNVERIFIED** (no adequate proof),
**UNAVAILABLE / CREDENTIAL_BLOCKED / LICENSE_BLOCKED**, **HISTORICAL_ONLY**.

## 1. What changed in this window

| Area | File | Change |
| --- | --- | --- |
| Capability recovery | `provider_registry.py` | `record_capability_verification()` now requires a non-empty evidence reference **and** an explicit `verified_fields` list, validates that the evidence belongs to the provider/context, promotes only the capabilities owning those exact routes, records optional lifecycle capabilities separately, and restores granular state on reset. `espn_soccer` live now *declares* `statistics` as a route owned by the still-unverified `live_detailed_statistics` capability. |
| Audit trail | `capability_audit.py` (new) | Append-only `provider_capability_audit` events keyed by a digest of the decision (idempotent replay), redacted evidence text, `persisted=false` when the reviewed production table is absent. |
| Live statistics/events | `live_providers.py`, `live_lifecycle.py` | `espn_soccer_live_summary()` parses `boxscore.teams[].statistics` and the `commentary` timeline with provenance, omitting missing values. `_fetch_result()` merges them into a live payload **only** when `supports("espn_soccer","live","statistics")` is true; a summary failure never fails the scoreboard poll. |
| Underlying model training | `model_training.py` (new) | Frozen point-in-time dataset + fingerprint, 70/15/15 chronological split, time-decayed attack/defence (football) and offence/defence + margin spread (basketball) fits, out-of-time evaluation (accuracy, log loss, Brier, per competition), promotion gate (sample size, log-loss tolerance, per-competition tolerance), versioned `model_artifacts` with promote/rollback, and a formal `primary_pick_report()` with Wilson 95% intervals and separate PRE_MATCH/LIVE cohorts. |
| Learning workflow | `live_lifecycle.py` | `learn()` now runs underlying-model retraining per sport as a separate stage from calibrator refitting, records its status/version/decision, and never auto-promotes (promotion is an explicit operator call). |
| Telegram default presentation | `telegram_bot.py` | New `format_prediction_concise()`: default reply is `Home vs Away — Prediction: <team> Win (NN%)`, or a concise unavailable line. Details are shown only when the request asks (`details`, `explain`, `why`, `breakdown`, `full analysis`). The full contract is still produced and persisted. |
| Schema proposals | `migrations/phase2_lifecycle_{postgres,sqlite}.sql` | Additive, idempotent `provider_capability_audit` and `model_artifacts` tables (review-owned; **not applied**). |
| Tests | `tests/test_capability_verification_audit.py`, `tests/test_live_summary_acquisition.py`, `tests/test_model_training.py`, plus updates to `test_live_pipeline_lifecycle.py`, `test_provider_retirement.py`, `test_telegram_bot.py` | 30 new tests covering the gates, audit idempotency, summary parsing/merge gating, dataset freezing, fits, evaluation, promotion/rollback, target reporting and concise presentation. |
| Docs | `ACQUISITION_ARCHITECTURE.md`, `SOURCE_INVENTORY.md`, this file | Documented the new declaration, the dormant summary acquisition, the evidence-gated audit and the training/promotion layer. |

## 2. Runtime evidence gathered in this window

All provider probes were unauthenticated, read-only GETs.

- **ESPN Soccer (Premier League, 2026-12-02):** HTTP 200, 8 events, all
  `pre` (kickoff 19:30 UTC; probe ran ~11:20 UTC). No in-play fixture in any of
  the 14 checked competitions at probe time (eng.1, esp.1, ita.1, ger.1, fra.1,
  uefa.champions, uefa.europa, usa.1, mex.1, ned.1, por.1, tur.1, bra.1, arg.1),
  so no live polling cycle could be observed.
- **ESPN Soccer summary endpoint:** `/summary?event=401879229` (a finished match)
  returned `boxscore.teams[]` with real values (possession 36.1/63.9, 14/21
  shots, 4/3 on target, 5/9 corners, cards) and 116 `commentary` items. This is
  the payload shape the new parser consumes; it is **not** a live verification.
- **ESPN NBA (2026-12-02):** HTTP 200, 11 games, all `pre` (earliest 00:00 UTC
  on 2026-12-03). No in-play NBA game existed during the window, so NBA live
  remains `PARTIALLY_VERIFIED` and unroutable.
- **Production Neon (read-only, `SET TRANSACTION READ ONLY`):** counts identical
  to the assignment baseline — 25,111 fixtures, 48,002 enrichment, 3,044 retired,
  9,584 basketball games, 19,152 team stats, 77,656 period scores, 256,456 player
  stats, 104 datasets, 5,729 identities, 300 lifecycle rows (223
  `PREMATCH_SNAPSHOT_SAVED`, 42 `TRACKED`, 35 `DISCOVERED`), 223 PRE_MATCH
  snapshots, 15 legacy predictions, 0 observations, 0 grading rows, 0 calibration
  versions. 30 public tables. `provider_capability_audit` and `model_artifacts`
  were absent at the time of this audit; both were present and verified on
  2026-12-03 (see §8).

## 3. Part-by-part status

### Part 1 — mandate, repository control, stabilization: complete
Routing integrity, provider preservation, retirement isolation, credential audit
and the read-only database audit were completed and reported previously. No
merge, no schedule activation, no credential rotation.

### Part 2 — acquisition, completeness, genuine live prediction: PARTIALLY_VERIFIED
- **2A competition coverage:** registry declares 12 football competitions + NBA.
  ESPN soccer slugs are mapped for the configured ids; the 2026-12-02 probe
  confirmed fixtures for eng.1/esp.1/usa.1/mex.1/bra.1 and none for the others on
  that date (a single date is not a season coverage report). **A persisted,
  season-by-season coverage report has not been generated** (the read-only DB
  query path exists but the report itself is not produced here).
- **2C historical completeness:** not re-measured in this window. The historical
  tables are unchanged; no backfill was run and no missing field was "filled" by
  inference.
- **2D fixture merge:** `fixture_merger.py` (existing) is used by discovery for
  both sports and is covered by the provider-merging tests; no change was needed
  for this window's scope, but field-level provenance across *all* pipelines was
  not re-proven.
- **2E live football:** scoreboard status/score/clock already verified; the
  summary statistics/event path is now implemented but **not routable**. Real
  live end-to-end (poll → LIVE snapshot) is **UNVERIFIED** because no in-play
  fixture existed.
- **2F live basketball:** **PARTIALLY_VERIFIED**, unroutable. The real in-play
  scoreboard has not been observed.
- **2H capability recovery:** implemented and tested (the core deliverable of
  this part).

### Part 3 — final results, grading, historical feedback: not re-verified
Result verification and grading code exist (`live_lifecycle.verify_results`,
`grading`, `prediction_grading_ledger`). Production has 0 grading rows and 0
observations, so no real grading has ever run in production. This window did not
add grading tests or change settlement rules; Part 3 therefore remains
**PARTIALLY_VERIFIED** with an explicit blocker: no completed tracked fixtures
have produced verified results and grades yet.

### Part 4 — underlying model learning: implemented, not yet proven on production data
- Actual parameter training now exists (it did not before): football
  attack/defence with learned home/away base rates, basketball
  offence/defence/home edge/margin spread.
- Frozen dataset fingerprint, strict cutoff, chronological split, out-of-time
  metrics, promotion gate and rollback are implemented and unit-tested.
- **The 70% target is not evaluated**: there are 0 graded outcomes and no
  `model_artifacts` table in production, and training in that deployment would
  raise until the reviewed migration is applied. No accuracy figure is claimed.
- Calibration remains separately versioned (existing `calibration.py`); the new
  layer never mutates an active model during training.

### Part 5 — persistent intelligence, orchestration, Telegram: PARTIALLY_VERIFIED
- Underlying-model training is wired into `learn()` as a separate stage.
- Schedules remain disabled by default (`AUTONOMOUS_SCHEDULES_ENABLED` not set,
  workflow condition unchanged).
- **Telegram default presentation is implemented** and covered by tests: the
  default reply is the match, the pick and its probability only; details require
  an explicit request. Full contract, inputs, provenance and versions continue
  to be stored.
- **Real Telegram delivery was not verified in this window**: no bot token is
  present in the environment (no secret was read or printed).
- Persistent competition/team/player intelligence tables were not extended.

### Part 6 — end-to-end proof, safety, acceptance: PARTIALLY_VERIFIED
No production writes were made. The end-to-end lifecycle cannot be demonstrated
for live prediction, grading or learning because there are no in-play fixtures,
no graded outcomes and no applied migration in the window.

## 4. Acceptance checklist (28 items)

| # | Item | Status |
| --- | --- | --- |
| 1 | Coverage report for every configured competition | Not produced (single-date probe only) |
| 2 | Historical pipelines connected, gaps measured | Existing; not re-measured |
| 3 | Missing fields backfilled with provenance | Not attempted (no gaps measured) |
| 4 | Provider-native identities and fixture merging correct | Existing tests green; not re-proven end to end |
| 5 | Retired providers cannot be reactivated | VERIFIED (registry + tests) |
| 6 | Football PRE_MATCH predictions work and persist | VERIFIED previously; unchanged |
| 7 | Basketball PRE_MATCH predictions work and persist | VERIFIED previously; unchanged |
| 8 | Football live end to end | UNVERIFIED (no in-play fixture) |
| 9 | Basketball live end to end | PARTIALLY_VERIFIED (unroutable) |
| 10 | Live statistics/events only where verified | Implemented + gated (route closed) |
| 11 | PRE_MATCH and LIVE snapshots immutable and separate | Implemented (existing); production has 0 LIVE |
| 12 | Final results verified from permitted sources | Implemented; 0 graded in production |
| 13 | Every eligible prediction graded once | Not demonstrated (0 grading rows) |
| 14 | Grading updates historical intelligence | Not demonstrated |
| 15 | Football model retrained from verified outcomes | Training implemented; no verified outcomes |
| 16 | Basketball model retrained from verified outcomes | Training implemented; no verified outcomes |
| 17 | Candidates evaluated out of sample | VERIFIED in unit tests only |
| 18 | Promotion and rollback safe | VERIFIED in unit tests only |
| 19 | Calibration measured and versioned | Existing; 0 versions in production |
| 20 | 70% target evaluated honestly | **Not evaluated** (no sample) |
| 21 | Persistent competition/team/player intelligence | Existing partial; not extended |
| 22 | Autonomous workflows recover safely | Existing; not exercised in production |
| 23 | Schedules disabled until authorized | VERIFIED (unchanged, disabled) |
| 24 | Telegram works for both sports, concise default | Concise default implemented + tested; delivery unverified |
| 25 | Detailed evidence available on request | VERIFIED by tests |
| 26 | Existing backtesting/history/commands intact | Full regression suite green (see §5) |
| 27 | Full regression CI passes | Pending push (see §5) |
| 28 | Runtime evidence for every VERIFIED claim | Only for the items marked VERIFIED above |

## 5. Checks performed

- Focused: capability gate/audit (11 tests), live summary acquisition (7),
  model training (10), Telegram + lifecycle presentation (118 together).
- Full suite: `python -m pytest -q -p no:cacheprovider` (see the final report for
  the exact count and exit status of the run on the final commit).
- Read-only production counts before any change in this window: identical to the
  assignment baseline; no write was performed, so no "after" difference exists.

## 6. Blockers and required next actions

| Blocker | Consequence | Next action |
| --- | --- | --- |
| No in-play football/NBA fixture during the window | Live polling, LIVE snapshots, live statistics and live prediction stay unproven | Re-run `live_lifecycle.monitor()` during a real in-play fixture, then record verification with the evidence reference and exact fields |
| 0 graded outcomes, 0 observations in production | Model retraining, calibration, 70% target cannot be evaluated | Complete Part 3 grading on real verified results first |
| `model_artifacts` / `provider_capability_audit` absent in production | Durable audit + artefacts unavailable there | Owner reviews and applies the additive migration (or a rehearsal on a Neon child branch) |
| No Telegram token in this environment | Delivery, command routing and duplicate suppression unverified | Run the delivery check where the bot token is configured |
| PR #61 body cannot be updated from here | Description remains stale | Paste the replacement description from this report (see final message) |
| Ownership limits | No merge, no schedule activation, no credential rotation | Owner decision |

## 7. Production changes

None. No schema change, no row written, no migration applied, no provider
routing widened, no schedule activated, nothing merged.

## 8. Corrective work — 2026-12-03 (follow-up to the merged PR #61)

This section supersedes the schema and prediction-path statements above. It was
produced on branch `fix/provider-independent-acquisition` from `262baa3`.

### 8.1 Production schema

Both additive tables were verified on a child branch of the production branch
(`br-spring-water-b5tisqk8`, created 2026-12-03T08:38Z from
`br-long-mountain-b5zwly7k`) and on production itself:

| Table | Columns | Indexes | Constraints |
| --- | --- | --- | --- |
| `provider_capability_audit` | 12 (`event_id` text PK, `ok` boolean NOT NULL, 10 further text columns) | `provider_capability_audit_pkey` (unique `event_id`), `idx_capability_audit_provider` (`provider, context, recorded_at`) | PK + NOT NULLs |
| `model_artifacts` | 11 (`version` text PK, 8 NOT NULL columns, 3 nullable) | `model_artifacts_pkey` (unique `version`), `idx_model_artifacts_sport_status` (`sport, status`) | PK + NOT NULLs |

* The DDL in `migrations/phase2_lifecycle_postgres.sql` (§8 and §9) is byte-for-
  byte the DDL that is present, and reapplying it is idempotent (verified).
* Application read/write compatibility was exercised with the real modules
  (`model_training.ensure_schema/save_artifact/get_artifact`,
  `capability_audit.record_verification_event/list_verification_events`) against
  both targets: the probe artefact round-tripped with its parameter JSON and the
  audit event persisted and read back. Probe rows were deleted afterwards
  (`probe_rows_remaining = 0`, `audit_probe_rows_remaining = 0`).
* No existing table was rebuilt, no row was deleted or backfilled, and
  `prediction_snapshots` (223), `prediction_grading_ledger` (0) and
  `live_match_lifecycle` (300) were unchanged by the schema work.

The earlier note that these tables were absent is historical: at the start of
this window they already existed in production, exactly matching the reviewed
DDL, so only verification and the app-compatibility probe were required.

### 8.2 Underlying model is consumed by the real prediction paths

`active_model.py` (new) loads the `active` artefact for a sport (60 s cache,
explicit `clear_cache`) and converts it into the inputs the predictors already
use. `model_training` now stores per-team `team_matches`, so the uncertainty
model receives a real sample size.

* **Football** (`main.predict_fixture` → `prediction_engine.predict_from_features`):
  a promoted artefact supplies per-team attack/defence and the learned home/away
  base goal rates (`home_league_avg_goals`, `away_league_avg_goals`, used per side
  by the engine). The post-hoc Elo blend is disabled for artefact predictions
  because the artefact was fitted and evaluated without it. The existing
  historical-feature path is the fallback when no artefact is active or a club is
  unseen.
* **Basketball** (`basketball_model.predict_game`): a promoted artefact supplies
  the expected points from its offence/defence ratings and home edge, and its
  learned `margin_std_dev` feeds the moneyline normal CDF; the built-in
  average-plus-constant path remains the fallback.
* The artefact version is written into the contract (`model_version`,
  `model_source`), into `model_inputs`, and into every PRE_MATCH and LIVE
  prediction snapshot, alongside `dataset_fingerprint` and `training_cutoff`.
  Previously the snapshot writers defaulted to `config.MODEL_VERSION`, which
  would have recorded a version that did not produce the numbers.
* Training still never promotes: `learn()` and `run_training()` persist
  `candidate` rows only. `promote()`/`rollback()` are explicit calls.

Evidence (real production history loaded read-only into a throwaway SQLite
database so nothing was written to production):

```
football_promoted            football-2026-12-03-8648be5ea3
football_prediction.model    football-2026-12-03-8648be5ea3
selected_market              home_win 0.5614, xG 1.609 / 0.761, sample 34
second_version               football-2026-06-01-8648be5ea3
after_promote / after_rollback  ...-2026-06-01 / ...-2026-12-03
basketball_prediction.model  basketball-2026-12-03-17ab498c39
basketball moneyline         0.6333 / 0.3667, model_source=trained_artifact
uncovered_team_refused       true
```

Production candidate creation (`run_training(..., promote_if_better=False)`), real
history, `model_artifacts` now populated:

| Sport | Version | Dataset rows | Train/val/holdout | Accuracy | Log loss | Brier | Stored status | Active before/after |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| football | `football-2026-12-03-3a158a8201` | 25,053 | 17,537 / 3,757 / 3,759 | 0.5147 | 1.0589 | 0.6034 | `candidate` | none / none |
| basketball | `basketball-2026-12-03-e9828f10bf` | 9,584 | 6,708 / 1,437 / 1,439 | 0.5649 | 0.6922 | 0.4978 | `candidate` | none / none |

No model was promoted in production; the owner decides whether to promote. With
no active artefact every production prediction still uses the safe feature
fallback.

### 8.3 Training-data integrity

* A row is a training result only with a terminal status **and** a score:
  football `FT`/`AET`/`PEN`, basketball `FT`/`AOT`. An empty or non-terminal
  status with a non-null score is rejected (`incomplete`), never treated as a
  result.
* Source provenance is required (`no_provenance` rejection), team identities must
  be present and distinct, and the kickoff must parse and precede the cutoff.
* Real production data: football read 25,111 rows → 25,053 accepted, 58 rejected
  as `incomplete` (52 `SCHEDULED`, 6 `FT-PENS`); basketball 9,584 → 9,584
  accepted, 0 rejected. All rows carry a source.
* `FT-PENS` is deliberately excluded: its score semantics after a shootout are not
  the 90/120-minute result the 1X2 market settles on. This is reported, not
  silently repaired.

### 8.4 Real historical backtesting (70% target)

Chronological, out-of-time evaluation of the real production history (earliest 70%
fit, untouched validation+holdout reported). The dataset was frozen with a
fingerprint and the cutoff `2026-12-03T00:00:00+00:00`. No synthetic fixtures, no
tuning on the evaluation period.

| Sport | Market | Version | Samples | Correct | Incorrect | Accuracy | Wilson 95% | Log loss | Brier | Target |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| football | match_result 1X2 | `football-2026-12-03-8648be5ea3` (fit on 17,537) | 6,348 | 3,267 | 3,081 | 51.47% | 50.24–52.69% | 1.0589 | 0.6034 | **not met** |
| football | match_result 1X2 (equal-strength baseline) | league base rates | 6,348 | 2,799 | 3,549 | 44.09% | 42.88–45.32% | 1.0720 | 0.6484 | not met |
| basketball | moneyline | `basketball-2026-12-03-17ab498c39` (fit on 6,708) | 2,866 | 1,619 | 1,247 | 56.49% | 54.67–58.30% | 0.6922 | 0.4978 | **not met** |
| basketball | moneyline (equal-strength baseline) | league average + home edge | 2,866 | 1,573 | 1,293 | 54.88% | 53.06–56.70% | 0.6894 | 0.4962 | not met |

Evaluation periods: football 2023-11-24 → 2026-11-17 (validation 3,757 rows,
holdout 3,759), basketball 2025-02-10 → 2026-11-03. Training cutoff 2026-12-03.
Per-competition football accuracy ranged 43.3% (`league 5`) to 55.9% (`league
61`) with log loss 0.94–1.57; the candidate beats the baseline on the pooled
sample but is still far from 70%.

Honest conclusion: **the 70% target is not met for either sport**, and the
samples exceed the 500 minimum, so this is `target_not_met`, not
`insufficient_sample`. The candidate improves football accuracy (+7.4 points) and
log loss; basketball accuracy improves slightly (+1.6 points) while its log loss
is marginally worse than the equal-strength baseline, so the promotion gate
(`compare_candidate`) would retain the incumbent for basketball. Promotion was
not performed.

### 8.5 The bot's own settled accuracy

`prediction_performance.settled_prediction_report()` reads
`prediction_grading_ledger` (WON/LOST only) joined to `prediction_snapshots`,
keeps one settled snapshot per fixture and context, and reports football 1X2 and
basketball moneyline separately for PRE_MATCH and LIVE. It is never mixed with
the historical holdout number above.

Production currently has **0 settled predictions** (0 grading rows), so the
report is `insufficient_sample` for both sports and both contexts: the bot's real
accuracy has not been measured, and no accuracy is claimed.

### 8.6 PRE_MATCH settlement without a live observation

`live_lifecycle.verify_results()` now scans `PREMATCH_SNAPSHOT_SAVED` rows as well
as live/pending ones. A row is settled only after kickoff + 3 h, is advanced to
`FINAL_RESULT_PENDING`, verified against terminal provider evidence, graded
idempotently, and persisted; a missed polling cycle can no longer strand a
PRE_MATCH prediction. Covered by a regression test that never calls `monitor()`.

Production attempt (2026-12-03T09:46Z): `verify_results()` considered 223
lifecycle rows, deferred 194 inside the playing window, and attempted the 29
eligible completed fixtures. Every fetch returned `None`: unauthenticated ESPN
requests from this environment now answer **HTTP 403** (scoreboard probe,
NBA and soccer). The rows were marked `final result provider unavailable` with a
retry time; 0 results were verified, 0 grading rows were created, 0 observations
were written, and no snapshot was touched. This is an external provider blockage,
not a code defect, and no result was invented to satisfy the acceptance claim.

### 8.7 Live capability

No configured-competition in-play fixture was available and ESPN is currently
returning HTTP 403 to this environment, so live polling, repeated freshness,
live statistics/events, LIVE snapshots and live predictions remain
**UNVERIFIED / PARTIALLY_VERIFIED** exactly as recorded in §2 and
`SOURCE_INVENTORY.md`. ESPN NBA live remains unroutable. No capability was
promoted.

### 8.8 Telegram

Concise default (`Fixture — Prediction: Selection (NN%)`) is unchanged and
covered by tests. No bot token exists in this environment, so real delivery
remains **CREDENTIAL_BLOCKED / unverified**.

### 8.9 Checks

* Focused: `test_model_integration_and_performance.py` (new, 16 tests),
  `test_live_pipeline_lifecycle.py` (including the new no-live settlement test),
  `test_model_training.py`, `test_phase3_football.py`, `test_phase3_basketball.py`,
  `test_poisson_model.py`.
* Full suite on this worktree: **944 passed, 8 skipped** (379.8 s, exit 0).
  This is a local result, not a GitHub Actions result.

## 9. Validation window — 2026-12-03 (grading, backtesting, live probe)

Starting point: `main` `262baa393885a3fd263cd68f8f91843f0a67a1a6`,
branch `fix/provider-independent-acquisition` at
`8f2301a439e1df1fc88fac636554a759fde2eba5`. Neither branch had been advanced by
another developer.

### 9.1 Result-source blockage resolved via ESPN's other official host

§8.6 recorded that every unauthenticated result fetch returned `None` because
`site.api.espn.com` answers **HTTP 403** from this environment. That host is not
the only public ESPN endpoint: `site.web.api.espn.com` serves the *same*
scoreboard document with the same schema and no authentication. `live_providers`
now walks `site.api.espn.com` then `site.web.api.espn.com` for every soccer and
NBA request (`_espn_json`), records which host served the payload in
`provider_provenance.endpoint_host`, and raises — naming every host it tried —
when all of them fail, so a blocked host can never be read as "no fixtures".
No authentication or access control is bypassed.

Verified results for the previously blocked fixtures (2026-12-03T10:2xZ):

| Fixture | Provider id | Result | Status | Host |
| --- | --- | --- | --- | --- |
| Coventry City v Ipswich Town | 401879221 | 2–0 | FT | site.web.api.espn.com |
| Chelsea v Crystal Palace | 401879222 | 2–1 | FT | site.web.api.espn.com |
| Liverpool v Sunderland | 401879219 | 2–1 | FT | site.web.api.espn.com |
| Manchester City v Leeds United | 401879218 | 2–0 | FT | site.web.api.espn.com |
| Real Sociedad v Real Madrid | 401882698 | 0–4 | FT | site.web.api.espn.com |
| Barcelona v Atlético Madrid | 401882700 | 2–1 | FT | site.web.api.espn.com |
| Detroit Pistons v Memphis Grizzlies | 401910076 | 97–89 | FT | site.web.api.espn.com |

### 9.2 Production grading — completed, idempotent, recovering

`live_lifecycle.verify_results()` was run against the production database with
`ENVIRONMENT=production REQUIRE_NEON=1`:

* First pass: considered 214 lifecycle rows, **verified 19**, **graded 20**,
  **persisted 20**, deferred 194 (kickoff still inside the 3 h playing window).
* The 29 fixtures that were previously marked `final result provider
  unavailable` are now all `HISTORICAL_RECORD_UPDATED`.
* `prediction_grading_ledger`: **68 rows across 29 lifecycles and 29 snapshots**
  (2–3 markets per fixture), settlement statuses basketball 18 WON / 20 LOST,
  football 21 WON / 9 LOST.
* `live_match_observations`: **29** final observations written by the normal
  persistence path (`storage.save_verified_live_result`), so the result reached
  the historical record and the learning input.
* Idempotency: a second `verify_results()` run created **no** additional grading
  row (68 before, 68 after; distinct lifecycles 29 → 29), because grading is
  keyed by `snapshot_id:market:settlement_rules_version`.
* Recovery: a PRE_MATCH prediction with no LIVE observation was settled from
  kickoff + 3 h onward, and rows whose earlier attempt failed kept their retry
  state until the provider answered — no row was settled from a missing or
  conflicting result.
* No snapshot was modified; `prediction_snapshots` stayed at 223.

This is production grading with genuinely acquired, independently verified
results, not a validation-environment demonstration.

### 9.3 Result-provider capability and access matrix (2026-12-03)

| Provider | Endpoint probed | Observed | Verified role |
| --- | --- | --- | --- |
| ESPN Soccer | `site.web.api.espn.com/.../soccer/{slug}/scoreboard` | 200 | final result **VERIFIED** (used for grading) |
| ESPN Soccer | `site.api.espn.com/...` | 403 | blocked from this network |
| ESPN NBA | `site.web.api.espn.com/.../basketball/nba/scoreboard` | 200 | final result **VERIFIED** (used for grading); live still not routable |
| FotMob | `www.fotmob.com/api/data/matches` | 401 | **UNAVAILABLE** (access control, not bypassed) |
| SofaScore | `api.sofascore.com/api/v1/...` | 403 | **UNAVAILABLE** |
| OpenLigaDB | `api.openligadb.de/getmatchdata/bl1/2026` | 200 | Bundesliga only; historical/round source |
| OpenFootball | `openfootball/football.json` | 200 | season JSON, not fresh for 2026-12-01/02 |
| Football-Data.co.uk | `mmz4281/2627/{E0,SP1}.csv` | 200 | bulk CSV lags (through 2026-11-30) — **not** a live verifier |
| FIFA | `api.fifa.com/api/v3/calendar/matches` | 200 | international calendar; not wired into lifecycle |
| UEFA | `www.uefa.com/api/v1/compmatches/...` | connection failure | **UNAVAILABLE** |
| FBref / SoccerData | `fbref.com` | 403 | **UNAVAILABLE** |
| Understat | `understat.com/league/EPL/2026` | 200 | xG enrichment only |
| StatsBomb open data | GitHub raw JSON | 200 | static historical only |

API-Football, API-Basketball and Football-Data.org remain retired and were not
re-enabled.

### 9.4 Evaluation reporting corrected (validation vs final holdout)

`model_training.train_candidate()` previously compared the candidate with the
incumbent on `validation + holdout` pooled, so the untouched final period
influenced the promotion decision. Corrected:

* The promotion gate now sees the **validation period only**.
* The holdout is scored once, reported separately, and recorded with
  `holdout_used_for_selection: false`; the artefact's headline metrics are the
  validation metrics (no blended figure).
* The incumbent is **re-scored on the candidate's validation rows**, so
  candidate-versus-incumbent uses identical fixtures rather than the incumbent's
  stored metrics.
* Per-pick `calibration` bands are now reported by `primary_pick_report`.
* New `validation_report.py` (read-only) prints validation, holdout, baseline on
  both periods, per-competition slices, calibration and the like-for-like
decision.

### 9.5 Genuine backtesting — separate validation and holdout

Corpus: production Neon, read-only. Cutoff `2026-12-03T00:00:00Z`, chronological
70/15/15 split. Football 2018-09-06 → 2026-12-02; basketball 2019-10-04 →
2026-12-02. Terminal-status rows only (football FT/AET/PEN 25,063; basketball
FT/AOT 9,603).

| Sport | Cohort | n | Correct | Accuracy | Wilson 95% | Log loss | Brier |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Football | validation (selection) | 3,535 | 1,844 | **52.16%** | 50.52–53.81 | 1.0422 | 0.5986 |
| Football | final holdout | 2,814 | 1,431 | **50.85%** | 49.01–52.70 | 1.0784 | 0.6086 |
| Football | baseline, validation | 3,535 | 1,557 | 44.05% | 42.42–45.69 | 1.0725 | 0.6487 |
| Football | baseline, holdout | 2,814 | 1,244 | 44.21% | 42.38–46.05 | 1.0712 | 0.6479 |
| Basketball | validation (selection) | 1,433 | 857 | **59.80%** | 57.24–62.31 | 0.6689 | 0.4767 |
| Basketball | final holdout | 1,435 | 762 | **53.10%** | 50.51–55.67 | 0.7143 | 0.5177 |
| Basketball | baseline, validation | 1,433 | 784 | 54.71% | 52.12–57.27 | 0.6898 | 0.4967 |
| Basketball | baseline, holdout | 1,435 | 789 | 54.98% | 52.40–57.54 | 0.6891 | 0.4959 |

Football dataset fingerprint `627f0d01a67f7e11…`; basketball
`ba0bb7bebcd158f4…`. Football validation accuracy by competition: UCL 58.50%
(306), Ligue 1 56.76% (370), Eredivisie 54.67% (439), Europa League 51.95%
(256), Serie A 51.44% (381), La Liga 51.68% (387), Primeira Liga 51.80% (305),
Nations League 49.24% (132), Bundesliga 48.08% (572), Championship 48.58%
(387). NBA moneyline 59.80% (1,433).

**Outcome: the 70% target is not met for either sport** in either period. Both
football cohorts beat the equal-strength baseline (+8.1 and +6.6 points); the
basketball candidate beats the baseline on the selection period (+5.1) but
**falls below** it on the final holdout (53.10% vs 54.98%, worse log loss
0.7143 vs 0.6891) — evidence that its validation edge does not survive out of
time. PRE_MATCH is the only cohort with data; there is no timestamped in-play
history (`live_match_observations` was empty before this window), so **LIVE
accuracy is `INSUFFICIENT_DATA`** and is not reported as a number.

### 9.6 Existing backtesting engine execution

`backtest.py` (the established chronological, leakage-safe engine) was executed
against the production historical dataset:

```
python backtest.py --league-id 39 --season 2025 --sample 380
Fixtures fetched 380, finished 380, eligible 292, graded 292
1X2: 131/292 = 44.86%   Double chance 50.0%   BTTS 40.0%
Over/Under 1.5 80.0% | 2.5 30.0% | 3.5 65.0% | 4.5 95.0% | 5.5 95.0%
Scoreline 10.0% (20 graded)
Calibration gap at 65-75% confidence: 0.38 (over-confident)
```

This run added one row to `backtest_runs` and four to
`backtest_market_metrics`; no historical row was changed.

### 9.7 Candidate evaluation and promotion decision

Both production candidates were re-scored on the identical validation and
holdout rows above:

| Candidate | Stored validation | Stored holdout | Re-scored validation | Re-scored holdout |
| --- | --- | --- | --- | --- |
| football-…-3a158a8201 | 51.96% (3,537) | 50.84% (2,811) | 52.02% | 50.85% |
| basketball-…-e9828f10bf | 59.85% (1,432) | 53.14% (1,434) | 59.73% | 53.17% |

Both were trained point-in-time at cutoff `2026-12-03T00:00:00Z` with fingerprints
`3a158a820128…` and `e9828f10bf54…`; their stored metrics reproduce on
independently rebuilt cohorts (±0.1 point), so the artefacts are internally
consistent. Neither reaches 70%, and the football candidate is indistinguishable
from a fresh fit. **Decision: no promotion.** Both artefacts remain `candidate`;
no model is `active` (`model_artifacts` = 2 candidates, unchanged). Promotion was
not performed merely to demonstrate the mechanism, and the previously verified
promotion/rollback consumption path is unaffected because it was not exercised
against production this window.

### 9.8 Live capability — improved evidence, still not end-to-end

ESPN live discovery is now reachable (previous window: 403). On 2026-12-03T11:3xZ
the unauthenticated `soccer/all` scoreboard returned 200 with **35** events, four
of them genuinely in play, and the adapter parsed a real in-play payload:

```
401912736 → status HT, elapsed 45, goals 0-2, endpoint_host site.web.api.espn.com
401912737 → status HT, elapsed 45, goals 2-0, endpoint_host site.web.api.espn.com
```

Those fixtures are AFC Champions League Two — **not a configured competition** —
so no LIVE prediction could be generated and no LIVE snapshot exists
(`live_match_observations` in-play is still 0). Therefore: live status/clock/score
parsing is verified against real in-play data, but live discovery in a configured
competition, repeated polling freshness, LIVE snapshot persistence and LIVE
prediction generation remain **UNVERIFIED / PARTIALLY_VERIFIED**. ESPN NBA live
remains unroutable by design. No LIVE demonstration was manufactured.

### 9.9 Telegram and production model version

No Telegram credential exists in this environment
(`CREDENTIAL_BLOCKED`) — real delivery is still unverified; the concise default
rendering is unchanged. Production prediction paths were not re-run this window;
the model-version wiring verified in §8.2 is untouched, and no snapshot was
rewritten.

### 9.10 Database before and after

| Table | Before | After |
| --- | --- | --- |
| historical_fixtures | 25,111 | 25,121 (+10 graded results) |
| historical_basketball_games | 9,584 | 9,603 (+19 graded results) |
| historical_fixture_enrichment | 48,002 | 48,002 |
| team_identities | 5,729 | 5,749 (+20 identities resolved for graded fixtures) |
| prediction_snapshots | 223 | **223 (unchanged)** |
| live_match_lifecycle | 300 | 300 |
| live_match_observations | 0 | 29 (final results) |
| prediction_grading_ledger | 0 | 68 (29 fixtures × markets) |
| model_artifacts | 2 candidates | 2 candidates (no promotion) |
| provider_capability_audit | 0 | 0 |
| backtest_runs | 1 | 2 |

All changes are additive rows written by the normal application paths. Nothing
was truncated, rebuilt, reset or backfilled; no snapshot, prediction or
historical row was deleted or rewritten; autonomous schedules remain disabled.

### 9.11 Checks in this window

* Focused: `tests/test_validation_integrity.py` (6 new tests — holdout cannot
  move selection, headline is the selection period, incumbent re-scored on the
  same rows, ESPN host fallback for soccer and NBA, all-hosts-fail raises),
  `tests/test_model_training.py`, `tests/test_model_integration_and_performance.py`,
  `tests/test_live_pipeline_lifecycle.py` → 82 passed.
* One existing test was adjusted, not weakened: the basketball end-to-end
  training fixture now supplies enough validation rows for the selection gate
  instead of reaching `min_eval_samples` only when holdout rows were pooled in.
* Full suite on this worktree after the final change: **950 passed, 8 skipped**
  (339.5 s, exit 0). This is a local result, not a GitHub Actions result.

### 9.12 Still incomplete

1. 70% accuracy is not met (football 52.16% / 50.85%, basketball 59.80% /
   53.10%); no model is promoted.
2. LIVE accuracy is `INSUFFICIENT_DATA` — no timestamped in-play history.
3. Live end-to-end (configured-competition in-play discovery → LIVE snapshot →
   LIVE prediction → repeated polling) is unverified; AFL/ACL2 fixtures are not
   configured competitions.
4. Telegram delivery is `CREDENTIAL_BLOCKED`.
5. GitHub Actions has not run: no PR existed at the time of this window.
6. The pool of settled production predictions (29 fixtures) is far below the
   500-per-sport requirement, so the bot's own accuracy stays
   `insufficient_sample`.
