# Integration and data-integrity audit — 2026-12-04

Scope: repository verification, PR status, workflow inventory, provider preservation,
read-only production audit, and the walk-forward backtest now required by the
model-validation charge. Every number below was read from the live Neon database
or produced by running the repository's own code. Nothing in production was
written, re-graded, backfilled or promoted.

Branch: `fix/provider-independent-acquisition` (not merged, not rebased).

---

## 1. Repository state (fetched, not assumed)

| Item | Verified value | How |
|---|---|---|
| Remote `main` | `262baa393885a3fd263cd68f8f91843f0a67a1a6` | `git ls-remote origin refs/heads/main` |
| Remote branch head | `0fe8708f245dbb9bd273024d57df89a7d8e26136` | `git ls-remote origin refs/heads/fix/provider-independent-acquisition` |
| Relationship | 4 ahead, 0 behind | `git rev-list --left-right --count HEAD...FETCH_HEAD` |
| `262baa3` ancestor of HEAD | yes | `git merge-base --is-ancestor` |
| Working tree | clean | `git status --porcelain` |
| Commits on branch | `10835fd`, `8f2301a`, `4b0c62c`, `0fe8708` | `git log` |

The previously reported SHAs were still accurate; they were re-verified rather
than trusted.

## 2. Pull request status — every applicable route attempted

| Route | Result |
|---|---|
| 1. GitHub CLI | `gh: command not found`; no `~/.config/gh`. |
| 2. GitHub REST API with credentials | `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_PAT` all unset; `git credential fill` returns `could not read Username for 'https://github.com'`; no `credential.helper` configured. |
| 3. Authenticated browser session | Cloud browser opened the compare page; the session is signed out (`Sign in` / `Sign up` in the header), so the create-PR form cannot be reached. The unauthenticated compare page does confirm "Able to merge", 4 commits, 24 files changed. |
| 4. GitHub integration / MCP action | No GitHub app is connected to this account; only Neon is connected. |
| 5. Credential helpers / other auth | None available (`cloud_git` supports fetch/pull/push only, no PR creation). |

Existing PRs: the only PR from this branch is **#61, closed**. There are **0 open
PRs** in the repository, so the follow-up PR does not yet exist. No duplicate PR
was created, and nothing was merged.

**Blocker:** creating a pull request requires an authenticated GitHub session or a
token with `pull_requests: write`. Both are absent. The ready-to-use PR body is in
section 10.

CI: `test.yml` triggers on `pull_request → main` and `push → jules-*` only, so a
push to this branch produces no run. There is therefore **no Actions result for
`0fe8708`** and none can exist until the PR is opened. Local test runs are not CI.

## 3. Workflow inventory

Statuses: VERIFIED / PARTIALLY_VERIFIED / UNVERIFIED / UNAVAILABLE /
HISTORICAL_ONLY / ACCESS_DENIED / CREDENTIAL_BLOCKED / LICENSE_BLOCKED.

| # | Workflow | Entry point | Tables | Status | Evidence / blocker |
|---|---|---|---|---|---|
| 1 | Historical acquisition | `main.py --historical-sync/--historical-queue`, `historical.yml` | `historical_fixtures`, `historical_basketball_games`, `historical_datasets` | VERIFIED | 25,121 football fixtures (12 leagues × 8 seasons) and 9,603 NBA games; registry per-league counts match actual within 10/2. |
| 2 | Historical enrichment | `--with-enrichment`, `fotmob_enrichment.py`, `football_csv_enrichment.py`, `football_reconcile_fixture_stats.py` | `historical_fixture_enrichment` | PARTIALLY_VERIFIED | 48,002 rows over 24,718/25,121 fixtures (98.4%); xG only 20,053 (79.9%); possession 29,448. Sources: fotmob 24,261, csv 11,907, reconciled 6,722, espn summary 5,112. |
| 3 | Upcoming fixture discovery | `live_lifecycle.discover()`, `main.py --autonomous discover` | `live_match_lifecycle`, `lifecycle_events` | VERIFIED | 300 lifecycle rows, 223 with `prediction_cycle_key`; kickoffs 2026-11-08 → 2026-12-16; providers `espn_soccer` 214, `espn_nba` 83, `fotmob` 3. |
| 4 | Pre-match acquisition | `live_providers.espn_soccer_*`, `espn_nba`, `data_resolver` | `live_match_observations` (final_result context), fixture rows | PARTIALLY_VERIFIED | Scoreboard/status/score confirmed. Detailed events/statistics are only used where the ESPN summary endpoint answered; live-detail capability is *not* inferred from the scoreboard. |
| 5 | Pre-match prediction | `main.predict_fixture`, `basketball_model`, `prediction_engine` | `prediction_snapshots` | VERIFIED | 223 PRE_MATCH snapshots (148 football, 75 basketball), all `model_version=v3.0.0`, `quality_gate=PASS`. |
| 6 | Snapshot persistence | `storage.save_prediction_snapshot` | `prediction_snapshots` | VERIFIED | Partial-unique `idempotency_key`; 0 duplicate keys in 223 rows; immutable inserts. |
| 7 | Live in-play acquisition | `live_lifecycle.monitor()` | `live_match_observations` | **UNVERIFIED** | All 29 observations have `lifecycle_context='final_result'`. There are **zero** in-play observations, so no live feature set exists in production yet. |
| 8 | LIVE prediction + snapshot | `live_lifecycle._inplay_snapshot()` | `prediction_snapshots` | **UNVERIFIED** | 0 of 223 snapshots are `LIVE`. Code path exists; it has never produced a production row. |
| 9 | Monitoring / status transitions | `live_lifecycle.monitor()` | `live_match_lifecycle`, `lifecycle_events` | PARTIALLY_VERIFIED | Stages observed: DISCOVERED, TRACKED, PREMATCH_SNAPSHOT_SAVED, HISTORICAL_RECORD_UPDATED. No in-play transition was ever recorded. `kickoff_passed_before_prematch` is the only `error_state` (45 rows). |
| 10 | Final-result acquisition | `live_lifecycle.verify_results()`, ESPN web host | `live_match_observations`, lifecycle | PARTIALLY_VERIFIED | 29 verified final results (10 football via `espn_soccer`, 19 basketball via `espn_nba`). All `FT`. No AET/PEN/AOT final result has been verified in production. |
| 11 | Prediction grading | `live_lifecycle.grade()` | `prediction_grading_ledger` | VERIFIED | 68 settled rows over 29 snapshots; unique `grading_key`, 0 duplicates; `settlement_rules_version=phase2.market_grading.v1`; all graded 2026-12-03. |
| 12 | Backtesting / model training | `model_training.run_training`, `validation_report.py`, `walk_forward_backtest.py`, `backtest.py` | `model_artifacts`, `backtest_runs` | VERIFIED | 2 candidate artefacts (football, basketball), 0 active by design; 2 backtest runs; new 6-fold walk-forward run below. |
| 13 | Confidence calibration / evaluation | `calibration.py` (`fit_platt_scaling`, `fit_isotonic_scaling`, `train_walk_forward_calibrator`, `evaluate_and_promote`) | `model_calibration_versions` | PARTIALLY_VERIFIED | Calibration code and walk-forward calibrator exist, but `model_calibration_versions` is **empty**. `calibration_version` on every snapshot is the static config label `v3.0.0`, not a fitted calibrator. Displayed confidence is the model's raw probability. |
| 14 | Candidate evaluation / promotion | `model_training.compare_candidate`, `promote`, `rollback` | `model_artifacts` | VERIFIED | Validation-only selection, untouched holdout, unique `version`, auditable rollback. Nothing promoted (0 active). |
| 15 | Persistent team/player/competition intelligence | `team_identity`, `basketball_enrichment.py`, historical features | `team_identities`, `historical_basketball_team_statistics`, `historical_basketball_player_statistics`, `historical_basketball_period_scores` | PARTIALLY_VERIFIED | 5,749 identities; 19,152 team-stat rows and 256,456 player-stat rows covering 9,576 games; 77,656 period scores. Football intelligence is per-fixture enrichment, not a persisted team-form layer. |
| 16 | Telegram commands / delivery | `telegram_bot.py` (`classify_intent`, `/predict`, `/predictions`, `/accuracy`, `/status`), `telegram_webhook.yml` | `bot_memory`, `operation_requests` | PARTIALLY_VERIFIED | Intent/formatting unit tests pass. **Delivery is CREDENTIAL_BLOCKED**: no `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TOKEN` or `TELEGRAM_CHAT_ID` in this environment. Formatting is not delivery. |
| 17 | Recovery / retries / diagnostics / scheduling | `provider_health.py`, lifecycle `retry_count`/`next_retry_at`/`error_state`, `--provider-health`, `--lifecycle-events` | `provider_health`, `lifecycle_events`, `operation_requests` | PARTIALLY_VERIFIED | Health, isolation-until and per-provider failure categories exist and are populated. Schedules remain gated on the repository variable `AUTONOMOUS_SCHEDULES_ENABLED`; its value cannot be read without repo-admin access, and no schedule was activated or changed here. |

## 4. Provider preservation

Authorised retirements only: API-Football, API-Basketball, Football-Data.org API.
No other provider adapter, mapping or provenance was removed.

| Provider | State in production | Notes |
|---|---|---|
| ESPN Soccer | healthy, last success 2026-12-03 | Scoreboard, status, score, final results verified. 562 `espn_scoreboard` + 10 `espn_soccer` historical rows. |
| ESPN NBA | healthy, last success 2026-12-01 | 9,584 `espn_url` + 19 `espn_nba` rows; final results verified. |
| FotMob | `authentication_failure`, 3 consecutive failures, `http_401` | Adapter and 24,261 enrichment rows preserved. Unauthenticated endpoints are blocked → affected capabilities are UNAVAILABLE, not retired. |
| API-Football | `healthy` (legacy key still present) | Retired from operational routing; its 2,193 historical fixtures are preserved as history. |
| API-Basketball | `isolated` (plan restriction) | Retired from operational routing. |
| Football-Data.co.uk CSV / OpenFootball / UEFA / OpenLigaDB / StatsBomb / Understat / FBref | historical only | Present in fixture `source` and `team_identities.provider` values; no live capability claimed. |

Live capability is reported per field, never inferred: an ESPN scoreboard response
proves status/score, not events or detailed statistics.

## 5. Production database audit (read-only)

| Table | Rows |
|---|---|
| `historical_fixtures` | 25,121 |
| `historical_basketball_games` | 9,603 |
| `historical_fixture_enrichment` | 48,002 |
| `historical_basketball_team_statistics` | 19,152 |
| `historical_basketball_player_statistics` | 256,456 |
| `historical_basketball_period_scores` | 77,656 |
| `historical_datasets` | 104 |
| `team_identities` | 5,749 |
| `prediction_snapshots` | 223 |
| `prediction_grading_ledger` | 68 |
| `live_match_lifecycle` | 300 |
| `live_match_observations` | 29 |
| `lifecycle_events` | 962 |
| `model_artifacts` | 2 |
| `model_calibration_versions` | 0 |
| `backtest_runs` / `backtest_market_metrics` | 2 / 8 |
| `provider_health` | 5 |
| `predictions` (legacy) | 15 |

Registry reconciliation: football registry sums to 25,111 against 25,121 stored
fixtures (10 discovered by the live lifecycle and not yet registered); basketball
9,584 against 9,603 (19 `espn_nba` lifecycle rows). Both gaps are lifecycle-added
fixtures, not missing data. Per-league totals match except league 39 (2,761 vs
2,769) and league 140 (2,897 vs 2,899).

Settled-row reconciliation: 25,121 − 52 `Scheduled` − 6 `FT-Pens` = **25,063**
football rows eligible for training, exactly the `settled_rows` the validation
report reports. `FT-Pens` is not in `FOOTBALL_COMPLETE_STATUSES`, so those 6 rows
are excluded rather than silently treated as FT.

### Data-integrity findings

* Idempotency is enforced by the database, not by convention: unique
  `uq_grading_key`, `uq_observation_key`, `lifecycle_events.event_key`, partial
  unique `idx_pred_snapshots_idem`, unique `model_artifacts.version`. **Zero
  duplicates** exist in any of them (verified by grouping).
* Every one of the 223 snapshots is `PRE_MATCH`; there is no LIVE snapshot and no
  in-play observation, so LIVE learning has no evidence base at all yet.
* `market_selection` is persisted in 0 snapshots. All 223 snapshots were written
  on 2026-12-01, before the selector integration landed in `0fe8708`
  (2026-12-03), so this is expected — but it means **no production prediction has
  yet exercised the selector end to end**.
* `calibration_version` is `v3.0.0` on every snapshot because it is read from
  `config.CALIBRATION_VERSION`. With `model_calibration_versions` empty, this label
  describes a version, not an applied calibration. This is the most important
  honesty gap in the confidence display and is the first thing Part 2F must fix.
* 0 snapshots carry `odds_comparison`, so EV/value is "not assessed" everywhere —
  correct behaviour without fresh odds (`ODDS_API_KEY` unset here).

## 6. Part 2 evidence — real historical evaluation

Datasets are frozen by `model_training.build_dataset`, which rejects rows without
kickoff, provenance, identity or a terminal status, and de-duplicates identical
fixtures. Both runs are read-only.

### 6.1 Single chronological split (`validation_report.py`)

| | Football (1X2) | Basketball (moneyline) |
|---|---|---|
| Rows read / settled | 25,121 / 25,063 | 9,603 / 9,603 |
| Split train/val/holdout | 17,544 / 3,759 / 3,760 | 6,722 / 1,440 / 1,441 |
| Date range | 2018-09-06 → 2026-12-02 | 2019-10-04 → 2026-12-03 |
| Validation accuracy (95% CI) | 0.5216 (0.5052–0.5381) | 0.5979 (0.5723–0.6230) |
| Validation log loss / Brier | 1.0422 / 0.5986 | 0.6689 / 0.4767 |
| Holdout accuracy (95% CI) | 0.5085 (0.4901–0.5270) | 0.5306 (0.5048–0.5563) |
| Holdout log loss / Brier | 1.0784 / 0.6086 | 0.7141 / 0.5176 |
| Dataset fingerprint | `627f0d01a67f…` | `7a1fbbc6052c…` |

### 6.2 Walk-forward (new, `walk_forward_backtest.py`)

Expanding window, 6 folds, final 40 % of history evaluated, each fold fitted only
on rows whose kickoff is strictly earlier than its test block. The same-instant
case is handled explicitly: fixtures sharing a kickoff are predicted together and
never train the model that predicts them.

**Football** — pooled n = 9,111

| Fold | Train | Test | Candidate acc | Candidate LL | Baseline acc | Baseline LL |
|---|---|---|---|---|---|---|
| 1 | 15,038 | 1,670 | 0.5266 | 0.9877 | 0.4275 | 1.0786 |
| 2 | 16,708 | 1,670 | 0.5402 | 1.0360 | 0.4613 | 1.0644 |
| 3 | 18,377 | 1,670 | 0.4916 | 1.0144 | 0.4174 | 1.0815 |
| 4 | 20,047 | 1,670 | 0.5329 | 1.0169 | 0.4627 | 1.0635 |
| 5 | 21,711 | 1,670 | 0.5323 | 0.9834 | 0.4443 | 1.0706 |
| 6 | 23,384 | 1,675 | 0.5190 | 1.1031 | 0.4337 | 1.0741 |

Pooled: accuracy **0.5230**, log loss **1.0212**, Brier **0.5927**, ECE **0.0380**.
Baseline: accuracy 0.4399, log loss 1.0726, Brier 0.6488.
**Brier skill score vs equal-strength baseline: +0.0865**; every fold beat it.

Per competition (pooled): 2 → 0.5796 acc / 0.9952 LL (n=735); 94 → 0.5466/0.9378
(n=858); 140 → 0.5425/0.9578 (n=1,152); 61 → 0.5345/0.9858 (n=999);
135 → 0.5195/0.9806 (n=1,126); 88 → 0.5187/0.9843 (n=1,041);
3 → 0.5096/**1.3539** (n=575); 39 → 0.5071/0.9978 (n=1,049);
78 → 0.5000/1.0164 (n=1,186); 4 → 0.4808/1.1217 (n=104);
**5 → 0.4051/1.4275 (n=274)**; 1 → 0.5833/1.0598 (n=12).
Leagues 5 and 3 are materially worse than the rest and league 1 has too few rows
to judge — a real regression to report, not to average away.

Calibration (football, pooled folds): 0.35–0.45 → 0.405 predicted / 0.384 observed;
0.45–0.55 → 0.498/0.473; 0.55–0.65 → 0.598/0.568; 0.65–1.00 → **0.764/0.690**.
Mild but systematic over-confidence at the top of the range.

**Basketball** — pooled n = 3,829

| Fold | Train | Test | Candidate acc | Candidate LL | Baseline acc | Baseline LL |
|---|---|---|---|---|---|---|
| 1 | 5,761 | 640 | 0.5759 | 0.6531 | 0.5305 | 0.6944 |
| 2 | 6,402 | 640 | 0.6182 | 0.6489 | 0.5728 | 0.6826 |
| 3 | 7,041 | 640 | 0.5997 | 0.6608 | 0.5322 | 0.6941 |
| 4 | 7,682 | 640 | 0.6238 | 0.6461 | 0.5486 | 0.6893 |
| 5 | 8,322 | 640 | 0.5865 | 0.6767 | 0.5299 | 0.6947 |
| 6 | 8,961 | 641 | 0.6328 | 0.6400 | 0.5672 | 0.6841 |

Pooled: accuracy **0.6062**, log loss **0.6542**, Brier **0.4628**, ECE **0.0143**.
Baseline: accuracy 0.5469, log loss 0.6898, Brier 0.4967.
**Brier skill score: +0.0682**, positive in all six folds.
Calibration: 0.45–0.55 → 0.526/0.504; 0.55–0.65 → 0.596/0.584;
0.65–1.00 → 0.719/**0.709**. Basketball is close to calibrated on this window;
its single-split holdout (0.715 predicted / 0.547 observed) shows that the last
season is the unstable part, which is exactly why one split is not enough.

### 6.3 What this does and does not establish

Establishes: both sports beat an equal-strength baseline out of time, consistently
across folds, with probability quality (log loss, Brier) also better.
Does **not** establish: that the candidate should be promoted (none was), that
LIVE prediction works (no LIVE data exists), or that 52 % football accuracy is
"good" — it is better than baseline and better than chance, nothing more.

Candidate artefacts remain `candidate`, active count remains **0**. No promotion,
no `model_calibration_versions` row, no production model change.

## 7. Part 3 status — acquisition and reliability

| Requirement | Status | Evidence |
|---|---|---|
| Fixture discovery, both sports | Production verified | 300 lifecycle rows; 2026-11-08 → 2026-12-16 kickoffs. |
| Pre-match prediction + snapshot | Production verified | 223 snapshots, unique idempotency keys. |
| Live in-play acquisition | **Blocked: no data** | 0 in-play observations. ESPN scoreboard gives status/score, not a verified in-play feature payload. |
| LIVE prediction | **Unverified** | 0 LIVE snapshots; cannot be demonstrated without in-play observations. |
| Lifecycle transitions | Partially verified | Discovered → tracked → pre-match snapshot → historical record update. No HT/suspended/abandoned transition has ever occurred in production data. |
| Final result + verification | Partially verified | 29 FT results via ESPN; no AET/PEN/AOT result yet. |
| Grading + idempotency | Production verified | 68 rows / 29 snapshots, unique keys, 0 duplicates. |
| Markets claimed | Conservative | Football: 1X2, double chance, over/under, BTTS, team goals. Basketball: moneyline, total points. Cards, corners, spreads, player props are **not** claimed (their `statistical_markets` payloads are empty). |

## 8. Part 4 status — learning and operational readiness

* The learning stage (`live_lifecycle.learn()`) exists and is wired to
  `calibration.evaluate_and_promote` and `model_training.run_training(...,
  promote_if_better=False)`.
  **Caution:** `evaluate_and_promote` can promote a *calibrator* automatically,
  while model-artefact promotion stays manual. That asymmetry is documented here
  and was **not** executed, because promotion is not authorised.
* Market-intelligence gates are intact: 30-sample floor, competition scope at 50,
  `INSUFFICIENT_DATA` / `NO_STRONG_MARKET` abstention. Production evidence is 10–19
  settled rows per segment, so the selector must and does abstain.
* Telegram delivery is CREDENTIAL_BLOCKED (no token/chat id). Commands and
  formatters are unit-tested only.
* Scheduling is untouched: no cron enabled, no workflow edited, no repository
  variable changed. AWS-style readiness report is deferred to the scheduling charge.
* Timezone handling: provider kickoffs are stored with explicit offsets
  (`+00:00`, `Z`) and Telegram renders local zone time; cross-day cases were
  covered by existing tests. Not re-verified against live delivery.

## 9. Remaining blockers

1. **PR creation**: no authenticated GitHub session, `gh`, or token. Needs either
   a connected GitHub integration or a `pull_requests: write` token.
2. **CI**: impossible before the PR exists; `test.yml` does not run on branch pushes.
3. **LIVE path**: zero in-play observations. Verifying Part 3C–E and Part 4's LIVE
   learning requires a genuinely in-progress fixture polled through `monitor()`.
4. **Telegram**: no bot token/chat id → `CREDENTIAL_BLOCKED`.
5. **Odds/EV**: no `ODDS_API_KEY`, so value is correctly reported as not assessed.
6. **Calibration**: no fitted calibrator; `calibration_version` is a static label.
   Fixing it requires fitting on validation data and an authorised promotion.
7. **Football league 5 and 3**: materially worse log loss; needs segment-specific
   investigation before any promotion.

## 10. Ready-to-use PR body

> Continues the provider-independent acquisition work on
> `fix/provider-independent-acquisition` (4 commits, `0fe8708`), based on `main`
> `262baa3`. Not merged; no production model promoted; schedules unchanged.
>
> **Evidence-based market selection.** `market_intelligence.py` selects a market
> only from settled `prediction_grading_ledger` evidence available before the
> decision timestamp, segmented by sport, market, selection/line and
> PRE_MATCH vs LIVE, with Wilson intervals, log loss, Brier and calibration. It
> abstains (`INSUFFICIENT_DATA` / `NO_STRONG_MARKET`) below the 30-settled-example
> floor instead of picking the highest raw probability.
>
> **Production grading and idempotency.** Unique `grading_key`, `observation_key`,
> `event_key` and partial-unique snapshot `idempotency_key`; verified zero
> duplicates across 68 ledger rows and 223 snapshots. Settlement rules unchanged.
>
> **Historical evidence requirements.** 25,121 football fixtures (12 leagues × 8
> seasons) and 9,603 NBA games; 48,002 enrichment rows. All 223 production
> snapshots currently abstain because every segment is far below the sample floor.
>
> **PRE_MATCH vs LIVE.** Kept separate in storage, evidence and evaluation. No LIVE
> snapshot or in-play observation exists yet, so LIVE learning is explicitly
> unverified rather than assumed.
>
> **Model training and backtesting.** Adds `walk_forward_backtest.py`: expanding
> window, six folds, strictly leak-free boundaries. Football pooled n=9,111,
> accuracy 0.5230, log loss 1.0212, Brier skill +0.0865 vs baseline; basketball
> pooled n=3,829, accuracy 0.6062, log loss 0.6542, Brier skill +0.0682. Both
> beat the equal-strength baseline in every fold. Two candidates remain
> unpromoted; zero active models.
>
> **Known limitations.** FotMob returns HTTP 401 (UNAVAILABLE, adapter preserved);
> no in-play observations; `calibration_version` is a static label with no fitted
> calibrator; no Telegram token in the agent environment; no odds key so EV is
> not assessed; football leagues 5 and 3 underperform.
>
> **Deliberately deferred.** Model/calibrator promotion, enabling schedules,
> in-play verification, and card/corner/spread/player-prop markets, each because
> the required evidence or authorisation is missing.

## 11. Reproduction

```bash
# Read-only production evaluation (needs NEON_DATABASE_URL in the environment)
python validation_report.py --out validation.json
python walk_forward_backtest.py --folds 6 --eval-fraction 0.40 --out walk_forward.json

# Focused checks
python -m pytest tests/test_walk_forward_backtest.py tests/test_validation_integrity.py \
                 tests/test_model_training.py -q
```

Both evaluators read history only, never write, never promote, and report
`INSUFFICIENT_DATA` rather than a metric when the sample is too small.
