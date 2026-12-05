# Post-merge recovery, branch integrity and production validation (2026-12)

Scope: verify the merged Phase 2 work, correct defects through a new branch, and
record real production evidence. No history was rewritten, nothing was merged,
no schedule was activated and no model or calibrator was promoted.

Evidence classes used below: **VERIFIED**, **PARTIALLY_VERIFIED**, **UNVERIFIED**,
**UNAVAILABLE**, **HISTORICAL_ONLY**, **ACCESS_DENIED**, **CREDENTIAL_BLOCKED**,
**LICENSE_BLOCKED**.

---

## 1. Repository state (verified from the remote, not from reports)

| Item | Value | Evidence |
| --- | --- | --- |
| Repository | `johndeere77900-cyber/Football-agent-` | `git remote -v` |
| Remote `main` | `20c56b6882722915627bb1dd035cce93326731e9` | `git rev-parse FETCH_HEAD` after `fetch` |
| Working branch | `fix/post-merge-production-validation` | this PR |
| Starting HEAD | `20c56b6882722915627bb1dd035cce93326731e9` | `git rev-parse HEAD` |
| Earlier reported base | `262baa393885a3fd263cd68f8f91843f0a67a1a6` | ancestor of `20c56b6` |
| PR #62 merge commit | `5e4d813267516ed5271e79de15dad621940813c5` | GitHub API, `merged_at 2026-12-05T00:21:46Z` |
| `20c56b6` ancestry | direct child of `5e4d813`, on `main` | `git log --graph` |
| Uncommitted changes at start | none | `git status` |

`20c56b6` is a post-merge commit pushed straight to `main` — the process failure
the brief describes. It was inspected rather than reverted (`git show --stat`):

* `PART5_VALIDATION_INTEGRITY_2026-12.md` (new evidence report)
* `multi_market_backtest.py` — same-kickoff evidence freezing, regulation-time
  settlement index, date/competition-season block bootstrap
* `tests/test_multi_market_leakage.py` (new, 13 tests)
* `validation_report.py` — block-bootstrap wiring

Diff shape: 4 files, 1560 insertions, 129 deletions. The change is additive to
already-merged work; no merged commit was duplicated or removed, so it was
preserved and only its gaps were corrected here.

## 2. PR state

* PR #62 (`fix/provider-independent-acquisition` → `main`): **closed and merged**
  at `5e4d813`. Not reopened, not rebased, not reverted.
* Open PRs at verification time: **none** (all recent PRs `state: closed`).
* This work is delivered by the new PR on
  `fix/post-merge-production-validation` targeting `main`. Not merged.

## 3. CI

| Commit | Workflow | Result |
| --- | --- | --- |
| `5e4d813` | PR Test Suite CI (run 47362229545) | success |
| `20c56b6` | PR Test Suite CI | **no run exists** |
| `20c56b6` | Autonomous Match Lifecycle (scheduled) | `skipped` (schedule gate) |

Root cause, verified in `.github/workflows/test.yml`: the workflow triggered on
`pull_request` and on `push` only to `jules-*`. A commit that reaches `main`
without a pull request therefore never ran the suite. That is why the reported
"1036 passed" for `20c56b6` was only ever a local result.

**Corrected in this PR:** `push: branches: [ main, "jules-*" ]`, so every commit
on `main` — including a direct post-merge push — is tested by the same suite a PR
would run. The PostgreSQL job shares the workflow triggers and is covered too.

Local suite on this branch: `python -m pytest tests -q -n 4 --dist loadfile
-p no:seleniumbase --timeout=240` → **1037 passed, 8 skipped** (1036 before the
new regression test). GitHub CI for this branch's final SHA is reported
separately; local results are never described as CI.

## 4. Acquisition inventory (what this validation actually exercised)

| Pipeline | Provider | Class | Evidence |
| --- | --- | --- | --- |
| NBA live status/score/clock/period | ESPN NBA | VERIFIED | genuine Q4 payload fetched and persisted (obs 42/43) |
| NBA final result | ESPN NBA | VERIFIED | `STATUS_FINAL` 107-98 persisted to `historical_basketball_games` |
| Football live status/score/clock | ESPN Soccer | PARTIALLY_VERIFIED | reachable (`soccer/all/scoreboard`, 62 events) but no supported competition was in play in this window |
| Football final result | ESPN Soccer | VERIFIED (production history) | 17 football `final_result` observations already stored |
| ESPN `site.api.espn.com` host | ESPN | ACCESS_DENIED from this sandbox | HTTP 403 for `summary?event=…` |
| ESPN `site.web.api.espn.com` fallback | ESPN | VERIFIED | HTTP 200, used by `live_providers` fallbacks |
| Telegram delivery | Telegram | CREDENTIAL_BLOCKED here | prior success: workflow run 47075510808 at `262baa3`, 2026-12-03T09:23Z |
| API-Football / API-Basketball / Football-Data.org | — | retired, not contacted | retirement policy unchanged |

No provider was retired, added, or re-routed in this change.

## 5. Production database

Target (read and written through the application only): Neon project
`dark-hall-82163232` (`football-basketball-prediction-bot`), branch `production`
(`br-long-mountain-b5zwly7k`), database `neondb`. Isolated branches
(`phase2-schema-validation-20261128`, `mcp-migration-…`) were not used as proof
of production behaviour.

### Before → after counts

| Table | Before | After |
| --- | --- | --- |
| `historical_fixtures` | 25128 | 25128 |
| `historical_basketball_games` | 9606 | **9607** |
| `historical_fixture_enrichment` | 48002 | 48002 |
| `historical_basketball_team_statistics` | 19152 | 19152 |
| `historical_basketball_period_scores` | 77656 | 77656 |
| `historical_basketball_player_statistics` | 256456 | 256456 |
| `team_identities` | 5763 | 5763 |
| `prediction_snapshots` | 224 | **225** |
| `live_match_observations` | 41 | **44** |
| `live_match_lifecycle` | 300 | 300 (one row updated) |
| `prediction_grading_ledger` | 109 | **115** |
| `model_artifacts` | 6 | 6 |
| `model_calibration_versions` | 8 | 8 |
| `lifecycle_events` | 1029 | 1029+ (appended) |

Every mutation is additive. No row, table, column, index or snapshot was
deleted, truncated, dropped, rebuilt or regraded. No schema migration was run.

### Every production mutation performed

1. `live_match_observations` +2 (`id` 42, 43): live Q4 polls of ESPN game
   `401909450` with provider payload, timestamp and provenance.
2. `prediction_snapshots` +1 (`id` 225): LIVE prediction for the same fixture,
   `basketball.live.v1` / `basketball.live.features.v1` / calibration `v3.0.0`,
   quality gate `PASS`, idempotency key
   `basketball:401909450:LIVE:2026-12-05T00:00Z:0`.
3. `live_match_lifecycle` for `basketball:espn_nba:401909450`: stage
   `INPLAY_OBSERVATION_RECORDED` → `FINAL_RESULT_PENDING` →
   `FINAL_RESULT_VERIFIED` → `PREDICTION_GRADED` → `HISTORICAL_RECORD_UPDATED`,
   provider status `Q4` → `FT`.
4. `live_match_observations` +1: the durable `final_result` observation for the
   verified 107-98 result.
5. `prediction_grading_ledger` +6: two markets each for snapshots 40, 224, 225.
6. `historical_basketball_games` +1: `401909450`, `FT`, Atlanta Hawks 107 –
   Philadelphia 76ers 98, league 12, source `espn_nba`.

## 6. PRE_MATCH proof

Snapshot `40` — Atlanta Hawks vs Philadelphia 76ers, `PRE_MATCH`, model
`v3.0.0`, `PASS`, kickoff `2026-12-05T00:00Z`, created
`2026-12-01T10:21:28Z` (before kickoff). Its `markets_json` is unchanged after
the match was graded, so the pre-match record is immutable after kickoff.

Settlements: moneyline `home_win` (0.644) **WON**; total_points `over 224.5`
(0.645) **LOST** (205 total points).

## 7. LIVE proof — basketball

Snapshot `225` was generated by the real lifecycle code
(`live_lifecycle.monitor` → `_basketball_inplay_snapshot`) from a genuine
in-play payload observed at `2026-12-05T02:35:58Z`:

* provider `espn_nba`, game `401909450`, status `Q4`, period 4, overtime false
* score at observation 101-95, clock remaining within Q4
* `model_inputs_json` carries provider provenance, observation timestamp,
  remaining game fraction and the regulation scoring basis
* output: moneyline `home_win` 0.953, total_points `under 224.5` 0.99999,
  expected_total 202.8

Separately, the pre-existing snapshot `224` (Q1, `2026-12-05T00:14:59Z`) is
still present with its original Q1 markets. Two LIVE snapshots of the same
fixture therefore coexist, each traceable to its own observation and cycle key —
PRE_MATCH is not overwritten and LIVE is not rewritten.

Repeat-run idempotency: a second monitor poll recorded a new observation (the
score genuinely changed between polls) but created **no** second snapshot,
because the idempotency key was identical. Repeated
`verify_results`/`grade` runs afterwards considered 0 rows and graded 0.

Settlements: snapshot 224 moneyline `away_win` **LOST**, total `over` **LOST**;
snapshot 225 moneyline `home_win` **WON**, total `under` **WON**.

## 8. LIVE proof — football

**UNAVAILABLE in this window.** Football observations in production are
`final_result` only (17 rows); there is no football `live` observation and no
football `LIVE` snapshot. At verification time the only in-play football matches
on the ESPN board were outside the authorised competition scope (USL, Peru Liga
1), so a genuine in-play football prediction could not be produced without
fabrication.

Evidence needed to close it: an ESPN Soccer fixture in one of
`[39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94]` polled while `1H/HT/2H`, with an
`elapsed` clock, producing a `LIVE` snapshot whose `model_inputs_json` carries
the in-play state.

## 9. Results, grading and repeat-run idempotency

Verified final result: ESPN NBA `STATUS_FINAL`, completed, four quarters, no
overtime, 107-98. `verify-results` persisted the `final_result` observation,
graded both snapshots of the fixture, and wrote the historical row. A second
`verify-results` run considered 0 rows; a `grade`-only run considered 0 rows.
Ledger rows for the fixture: 6 (`snapshot:market:phase2.market_grading.v1`),
no duplicates.

Production ledger after grading: 115 rows —
basketball moneyline 13 W / 12 L, basketball total_points 12 W / 13 L,
football match_result 11 W / 6 L, double_chance 14 W / 3 L, btts 6 W / 11 L,
over_under 6 W / 1 L, team_goals 7 W / 0 L. These are small, market-specific
samples and are not reported as a headline accuracy.

## 10. Learning and promotion state

`model_artifacts` holds 6 rows, every one `status = candidate` (football
candidate accuracy 0.517, basketball 0.598 on the trained cut-off). The 8
`model_calibration_versions` rows are all `status = candidate` with
`decision = no_material_improvement` and `promoted_at = NULL`. No production
model or calibrator was promoted, no threshold was lowered, and the selector's
30-sample evidence floor is untouched. `market_selection` in snapshot 224 still
reports `INSUFFICIENT_DATA` / `no_market_meets_evidence_gate`.

## 11. Telegram and schedules

Telegram: **CREDENTIAL_BLOCKED** in this environment (no `TELEGRAM_BOT_TOKEN`).
Delivery is not claimed. The last recorded successful delivery is workflow run
`47075510808` (`Telegram webhook`, `success`) at commit `262baa3` on
2026-12-03T09:23Z; that is historical evidence, not a re-verification today.

Schedules: **disabled**. `AUTONOMOUS_SCHEDULES_ENABLED` is not `true`, so every
scheduled `Autonomous Match Lifecycle` run concludes `skipped` (runs 11-19). No
schedule was enabled, and all production lifecycle work above was executed
manually against a single named fixture.

## 12. Defect corrected in this branch

`live_match_lifecycle.last_processed_at` was only refreshed when the stage
changed. A continuously polled fixture kept `last_processed_at =
2026-12-05T00:14:57` while the same row was polled at `02:36`. The monitor now
passes the observation timestamp on the in-place
`INPLAY_OBSERVATION_RECORDED` refresh, so a quiet poll still proves monitoring is
alive. Regression test:
`tests/test_live_part3.py::test_unchanged_poll_still_refreshes_last_processed_at`.

## 13. Remaining blockers

1. **Football LIVE in production** — UNAVAILABLE in the window; see §8.
2. **Telegram end-to-end delivery** — CREDENTIAL_BLOCKED here; needs a valid bot
   token outside this environment.
3. **Selector evidence floor** — production segments remain far below 30 settled
   examples per market/competition, so the selector abstains by design. Closing
   it requires accumulated verified results, not a lower gate.
4. **Snapshot 224 grading** — closed by this run (graded WON/LOST pair); further
   regression of the same fixture is prevented by the grading key.
5. **CI on main** — corrected here; requires this PR to be merged before `main`
   commits are covered.

## 14. Roadmap status

| Stage | Status | Basis |
| --- | --- | --- |
| Discovery and pre-match persistence | COMPLETE (VERIFIED) | 225 snapshots, 131 football + 52 basketball pre-match lifecycles |
| Basketball LIVE prediction | COMPLETE (VERIFIED) | snapshots 224 and 225, real Q4 observation |
| Football LIVE prediction | BLOCKED (UNAVAILABLE) | no in-scope fixture in play |
| Lifecycle management | COMPLETE (VERIFIED) | stage chain for `basketball:espn_nba:401909450` |
| Final result verification | COMPLETE (VERIFIED, NBA) / PARTIALLY_VERIFIED (football) | 22 basketball and 17 football final observations |
| Grading and idempotency | COMPLETE (VERIFIED) | 115 ledger rows, repeat runs graded 0 |
| Performance evaluation | COMPLETE (code) / PARTIALLY_VERIFIED (data) | small samples, honest abstention |
| Model learning and candidates | COMPLETE (VERIFIED candidate creation) | 6 candidate artifacts, none promoted |
| Promotion and rollback | NOT ACTIVE by design | no candidate passes the gates |
| Persistent intelligence | PARTIALLY_VERIFIED | H2H/form/competition tables present; not re-derived here |
| Telegram | CREDENTIAL_BLOCKED | no token in this environment |
| Scheduling | COMPLETE but DISABLED | gate verified `skipped` |
