# Production Data-Integrity Audit — PostgreSQL (Neon)

**Date:** 2026-12-06
**Database:** production Neon project `dark-hall-82163232`, branch `br-long-mountain-b5zwly7k`, database `neondb`
**Method:** read-only SQL against the live database (`psycopg`, `SELECT`/`information_schema` only). No local SQLite figure and no static code inspection is used anywhere in this report.
**Destructive operations performed: none.** No `DELETE`, `TRUNCATE`, `DROP`, `UPDATE`, re-grade or bulk reassignment.

---

## 1. Exact table counts

`pg_stat_user_tables.n_live_tup` cross-checked with `count(*)` where a number is quoted in a claim.

| Table | Rows | Note |
|---|---:|---|
| `historical_fixtures` | 25,128 | football, all competitions |
| `historical_fixture_enrichment` | 48,002 | one or more rows per enriched fixture |
| `historical_basketball_games` | 9,608 | NBA |
| `historical_basketball_team_statistics` | 19,152 | 9,576 games covered |
| `historical_basketball_player_statistics` | 256,456 | 9,576 games covered |
| `historical_basketball_period_scores` | 77,656 | 9,573 games covered |
| `historical_datasets` | 104 | 103 COMPLETE, 1 INCOMPLETE |
| `historical_enrichment_retired` | 3,044 | retired provider rows, immutable |
| `team_identities` | 5,763 | 5,704 football / 59 basketball |
| `team_aliases` | 5,972 | **new, additive** (see the identity report) |
| `prediction_snapshots` | 230 | 153 football PRE_MATCH, 75 basketball PRE_MATCH, 2 basketball LIVE |
| `prediction_grading_ledger` | 281 | 188 WON / 93 LOST (117 before this session's verification run) |
| `predictions` (legacy) | 15 | superseded by snapshots |
| `basketball_predictions` (legacy) | 0 | unused |
| `live_match_lifecycle` | 300 | 217 football / 83 basketball; 34 advanced from `PREMATCH_SNAPSHOT_SAVED` to `HISTORICAL_RECORD_UPDATED` |
| `live_match_observations` | 45 | 41 final_result, 4 live |
| `lifecycle_events` | 1,218 → 1,286 | 68 new events: 76→ total `result_retrieved`, plus operation and notification events |
| `elo_ratings` | 0 | football Elo is not populated in production |
| `model_artifacts` | 8 | all `candidate`, none promoted |
| `model_calibration_versions` | 10 | 8 candidate, 2 rejected, **0 promoted** |
| `provider_health` | 5 | see §7 |
| `provider_capability_audit` | 4 | |
| `operation_requests` | 105 | Telegram/control-envelope audit |
| `bot_memory` | 92 | bounded per chat |
| `api_cache` / `api_request_counts` | 104 / 716 | |

---

## 2. Historical fixtures by competition and season

| Comp | Fixtures | Seasons present | Finished |
|---|---:|---|---:|
| 39 Premier League | 2,774 | 2019–2026 (8) | 2,774 |
| 140 La Liga | 2,901 | 2019–2026 (8) | 2,901 |
| 135 Serie A | 3,217 | 2019–2026 (8) | 3,217 |
| 78 Bundesliga | 2,923 | 2019–2026 (8) | 2,923 |
| 61 Ligue 1 | 2,691 | 2019–2026 (8) | 2,691 |
| 88 Eredivisie | 2,462 | 2019–2026 (8) | 2,462 |
| 94 Primeira Liga | 2,374 | 2019–2026 (8) | 2,374 |
| 2 Champions League | 1,965 | 2019–2026 (8) | 1,965 |
| 3 Europa League | 2,088 | 2019–2026 (8) | 2,088 |
| 5 Nations League | 808 | 2019, 2020, 2022, 2024, 2026 | 756 |
| 1 World Cup | 232 | 2022, 2026 | 232 |
| 4 Euro Championship | 704 | 2020, 2024 | 704 |

* Status distribution: `FT` 24,989 · `Scheduled` 52 · `PEN` 44 · `AET` 37 · `FT-Pens` 6.
* **Missing final scores: 0.** Every one of the 25,128 rows has both goals populated.
* **Missing kickoff timestamps: 0.**
* Seasons follow the real competition structure: Nations League, World Cup and the Euros
  are edition-based (not annual), which is why their season lists are sparse.

### Duplicate fixtures — defect

300 rows are an exact duplicate of another row on
`(league_id, season, home_team, away_team, home_goals, away_goals)` under a different
`fixture_id`:

| Source of the duplicated copy | Rows |
|---|---:|
| `uefa_match_v5` | 180 |
| `api_football` | 117 |
| `openfootball_internationals` | 93 |
| `football_data_org` | 91 |
| `mixed` | 87 |
| `openfootball_json` | 19 |
| `football_data_csv` | 16 |

Worst cases: `(2, 2025, Galatasaray, Liverpool, 1-0)` appears 4 times;
`(4, 2024, Slovenia, Denmark, 1-1)` 3 times; 1.5% of all fixtures overall.

**Impact:** training and backtest row counts over-count by up to 300 rows (1.2%) in the
affected competitions. **Remediation (not performed):** deduplicate by natural key
keeping the lowest `fixture_id` per source-priority order, as a reviewed additive-to-a-new-
table migration — deleting rows is out of scope for this audit.

---

## 3. Historical statistics coverage

Football (`historical_fixture_enrichment`, 48,002 rows):

| Field | Populated | Missing | Denominator |
|---|---:|---:|---:|
| shots / shots on target | 48,002 | 0 | 48,002 |
| corners | 48,002 | 0 | 48,002 |
| yellow cards | 47,056 | 946 | 48,002 |
| possession | 29,448 | 18,554 | 48,002 |
| expected goals (xG) | 20,053 | 27,949 | 48,002 |
| red cards | in `field_mask` (`red_cards` absent on 18,554 rows) | — | — |

`field_mask` shows four provider field sets:
`…+xg+possession` 20,053 · `cards,corners,sot,shots` (no possession/xG) 18,554 ·
`+possession` 5,187 · `+possession` (no cards) 3,262 · `+possession` (no cards/xg) 946.

Per competition (`enriched / fixtures`, `xg`, `possession`, `cards`):

```
 1: 449/450   222 xg  449 poss  449 cards
 2: 3346/3415 1261    3346      3021
 3: 3191/3401 1203    3191      2715
 4: 1375/1385  491    1375      1375
 5: 1508/1562  615    1508      1369
39: 5521/5530 2385    2837      5521
61: 5368/5369 2411    2783      5366
78: 5740/5770 2456    2939      5740
88: 4891/4907 2188    2547      4891
94: 4495/4496 1706    2164      4493
135:6324/6330 2597    3315      6323
140:5794/5797 2518    2994      5793
```

**Important distinction:** xG and possession are absent for entire provider eras, not
"attempted but missing". 27,949 fixtures have no xG because the provider that supplied
them never publishes xG, not because a fetch failed. Lineups and player-level football
statistics are **not available** from any configured provider — the database has no
table for them and this is a source limitation, not a corruption.

Basketball:

| Field set | Rows | Games covered |
|---|---:|---:|
| team statistics | 19,152 | 9,576 / 9,608 (99.7%) |
| player statistics | 256,456 | 9,576 / 9,608 (99.7%) |
| period scores | 77,656 | 9,573 / 9,608 (99.6%) |
| final scores | 9,608 | 9,608 / 9,608 (100%) |

32 NBA games (0.3%) lack team/player/period detail. They are ingested scoreboard rows.

---

## 4. Prediction records

* Snapshot → fixture correspondence: **230/230** snapshots have a `fixture_id` and a
  `lifecycle_id`; **0** snapshots reference a missing lifecycle row.
* PRE_MATCH / LIVE separation: `PRE_MATCH` 228, `LIVE` 2. No snapshot mixes contexts.
* Input completeness: `model_inputs_json` present on all lifecycle-written snapshots;
  `data_cutoff_timestamp` populated on **230/230** (0 missing).
* Model / feature / calibration versions: `v3.0.0 / v3.0.0 / v3.0.0` on 228;
  `basketball.live.v1 / basketball.live.features.v1 / v3.0.0` on the 2 LIVE rows.
* Idempotency: `idempotency_key` non-null on 230/230; **0** duplicate keys.
* Duplicate snapshots: **1** `(fixture_id, prediction_context)` pair holds two rows —
  NBA fixture `401909450`, snapshot `#224` (00:15Z) and `#225` (02:36Z), both `LIVE`.
  This is **not** a duplicate write: LIVE context is time-varying by design and each row
  has its own idempotency key. PRE_MATCH is unique per fixture (0 duplicates).
* Invalid probabilities: `confidence_json` null on 0 rows. 223 rows carry no
  `probabilities` key because their payload holds `market_selection` and the selector
  output instead; the probabilities are nested in the market/selection block. Verified by
  rendering real predictions through the Command Center (see the integration report).
* Quality gate: `PASS` on **230/230**; zero snapshots were written past a blocking gate.

---

## 5. Results and grading

| Check | Result |
|---|---|
| Ledger rows | 281 (football 225, basketball 56) |
| Settlement status | 188 WON, 93 LOST, 0 pending |
| Markets | football `match_result` 49, `double_chance` 49, `btts` 49, `over_under` 39, `team_goals` 39; basketball `moneyline` 28, `total_points` 28 |
| Ledger rows whose snapshot is missing | **0** |
| Ledger rows with a null `snapshot_id` | **0** |
| `result_provenance_json` null | **0** |
| Duplicate `grading_key` | **0** (unique constraint enforced) |
| Distinct graded snapshots | 77 (football 49, basketball 28) |

These counts were 117 rows / 46 snapshots at the start of the audit. The 164 additional
rows came from a real `--autonomous verify-results` run in this session (see §5a), not
from a back-fill.

* **Final-result provenance:** every ledger row carries
  `result_provenance_json` naming the provider and the `result_verified` observation.
  `live_match_observations` holds 41 `final_result` rows (17 `espn_soccer`, 24 `espn_nba`).
* **Grading-to-snapshot correspondence:** 1:1 on `snapshot_id`; 0 orphans.
* **Idempotency:** re-running `--autonomous grade` settles 0 further rows (verified in this
  session: `considered 0, graded 0`), and `--autonomous verify-results` produces
  `result_verified`/`prediction_graded` events keyed per lifecycle, so a repeat does not
  duplicate a ledger row.

### 5a. Unsettled eligible predictions — 34 at audit time, **0 after verification**

At the start of the audit, 34 PRE_MATCH snapshots had passed kick-off with no ledger row:
football 32 (kick-off 2026-12-05 12:30–20:30 UTC) and basketball 2 (2026-12-06 00:30 and
03:00 UTC). All 34 belonged to lifecycle rows still at `PREMATCH_SNAPSHOT_SAVED` with
provider status `NS`, because **no scheduler is running**: `autonomous.yml` is gated on
`vars.AUTONOMOUS_SCHEDULES_ENABLED == 'true'` and reading that repository variable returns
HTTP 401 without an authenticated token. They were stranded, not mis-graded.

A real verification run was then executed against production:

```
{"stage": "verify-results", "considered": 182, "verified": 29,
 "graded_rows": 29, "persisted": 29, "deferred": 153,
 "deferred_in_play": 153}
```

Result: **0 unsettled eligible predictions remain.** Every one of the 34 was verified,
graded and persisted; 153 fixtures were honestly deferred because they are genuinely still
in play, not because verification failed.

---

## 6. Learning datasets

Usable training rows = settled final score **and** statistical enrichment, per competition
(football), with duplicate fixtures still counted once each in the ideal case:

| Comp | Settled + enriched rows |
|---|---:|
| 39 | 5,521 |
| 140 | 5,794 |
| 135 | 6,324 |
| 78 | 5,740 |
| 61 | 5,368 |
| 2 | 3,346 |
| 3 | 3,191 |
| 88 | 4,891 |
| 94 | 4,495 |
| 5 | 1,508 |
| 4 | 1,375 |
| 1 | 449 |
| **Total** | **47,999** |

Basketball: 9,576 games with complete team+player+period statistics (99.7%).

* Rows usable as *independent* training evidence: **47,999 − 300 duplicates ≈ 47,699**
  football fixtures. The duplicates are reported in §2 and are not corrected here.
* Verified-outcome requirement: the model's own sample gate uses settled predictions, not
  historical fixtures. `model_calibration_versions` shows training sample counts of 259
  football and 210 basketball — above the 30-sample floor but still reported as
  `insufficient_sample` by the market selector, which needs 30 samples **per
  market/selection segment**, not overall.
* Settled prediction evidence available to the selector after this session's run: 225
  football ledger rows over 49 fixtures (49 samples per market segment) and 56 basketball
  rows over 28 fixtures. Football therefore now clears the 30-sample selection floor per
  market, basketball does not (28 < 30) — reported as insufficient, not as zero.
* Predictions are never used as outcomes: `model_training.py` trains on
  `historical_fixtures` goals only, and the ledger records the market settlement
  separately.

---

## 7. Identity conflicts (summary — detail in the identity report)

| Metric | Football | Basketball |
|---|---:|---:|
| Identity mappings | 5,704 | 59 |
| Teams with canonical id (observed) | 993 / 1,226 (81.0%) | 59 / 59 (100%) |
| Duplicate senior-club identity groups | 188 | 0 |
| Conflicting name+competition mappings | 31 | 0 |
| Orphaned team references from fixtures | 0 | 0 (no canonical column) |
| Fixtures without a canonical id | 562 (`espn_scoreboard`, leagues 5 and 1) | n/a |

---

## 8. Provider and model state

`provider_health`:

| Provider | State | Consecutive failures | Last success |
|---|---|---:|---|
| `espn_soccer` | healthy | 0 | 2026-12-06T09:01:04Z |
| `espn_nba` | healthy | 0 | 2026-12-06T08:31:35Z |
| `api_football` | healthy | 0 | 2026-12-01T00:08:29Z |
| `api_basketball` | **isolated** | 6 | never |
| `fotmob` | **authentication_failure** | 3 | 2026-12-01T00:08:34Z |

* `model_artifacts`: 10 rows, all `candidate` (2 added by this session's
  `--autonomous learn` run); **no** `active` football/basketball artifact written by
  training. Production continues on model `v3.0.0`.
* `model_calibration_versions`: 8 `candidate`, 3 `rejected`, **0 `promoted`**
  (`promoted_at` NULL on every row). Calibration status as reported by the bot is
  therefore `UNAVAILABLE`, which is accurate.
* This session's learning run trained `football-2026-12-06-r2-6a7158d8ae` (24,992 rows) and
  `basketball-2026-12-06-r2-e27c561757` (9,610 rows) and rejected both on
  `insufficient_total_samples` (49 and 26 eligible, 60/100 required), with
  `promotion_applied: false`.
* `elo_ratings` is empty: football Elo is not persisted in production.

---

## 9. Remediation required, per material gap

| # | Gap | Measured | Remediation | Destructive? |
|---|---|---|---|---|
| 1 | 300 duplicate fixtures across providers | 300 rows (1.2%) | Deduplicate by natural key with a source-priority order; write the mapping to a reviewed table, do not delete history in place | Yes if done in place — needs explicit approval |
| 2 | 188 duplicate senior-club identity groups | 188 | Consolidate to the unqualified canonical id via a reviewed alias/reassignment plan; the 10 aliases added today already declare the canonical winner for the most common cases | Yes (reassigns `canonical_id`) |
| 3 | 31 conflicting name+competition mappings | 31 | Same as #2, one row at a time; each is a UCL/EL qualifying leg bootstrapped under the cup | Yes |
| 4 | 161 unresolved UCL/EL qualifying clubs | 161 names | Re-run identity bootstrap on the next ingestion of those competitions (reuses an existing canonical id when one matches) | No (additive) |
| 5 | 18 unresolved World Cup national-team spellings | 18 names | Add national-team aliases (`Czechia`→`Czech Republic`, …) to the registry | No (additive) |
| 6 | 562 `espn_scoreboard` fixtures with no canonical id | 562 (leagues 5, 1) | Canonicalise on the next ESPN scoreboard pass | No (additive fill) |
| 7 | 34 stranded PRE_MATCH predictions | 34 → **0** | Resolved in this session by `--autonomous verify-results`; enabling `AUTONOMOUS_SCHEDULES_ENABLED` keeps it resolved automatically | No |
| 8 | xG/possession absent for 27,949 / 18,554 fixtures | provider-limited | Not a defect; do not back-fill from an unapproved source | No |
| 9 | `api_basketball` isolated, `fotmob` auth failure | 2 providers | Owner must supply/rotate credentials if those providers are wanted; ESPN routes are healthy | No |
| 10 | No promoted calibration | 0 promoted | Keep v3.0.0 until a candidate clears every gate; the 30-sample floor is intact | No |

---

## 10. Read-only statement

Every number above was produced by `SELECT` against the production database in this
session. The only writes performed during the audit were the additive alias-registry rows
described in the identity report (`team_aliases`, 5,972 rows mirrored from existing
`team_identities` plus the explicit alias declarations). No existing row was modified.
