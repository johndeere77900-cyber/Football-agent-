# Part 4 — Multi-market prediction, best-market selection and measured evaluation (2026-12)

Branch `fix/provider-independent-acquisition` · base `main` `262baa3` · starting HEAD `a6ed654`

This report covers the multi-market assignment: audit the prediction architecture,
make every supported football market generate and settle independently, strengthen
the evidence-based best-market selector, measure each market and the selector
itself on historical data with no leakage, and complete the remaining Part 3 LIVE
production verification where a genuine in-play window exists.

Everything below is either measured from the production database or produced by a
repeatable command in this repository. Nothing was promoted, recalibrated or
backfilled.

---

## 1. Starting state (verified before changes)

| Item | Value |
| --- | --- |
| HEAD | `a6ed654` ("Record the Part 3 live evidence, provider matrix and remaining blockers") |
| Main | `262baa3` |
| Production ledger rows | 79 |
| Production snapshots | 223 (148 football PRE_MATCH + 75 basketball PRE_MATCH, 0 LIVE) |
| Live observations | 33 (11 football `final_result`, 22 basketball `final_result`) |
| Football lifecycle rows | 137 `PREMATCH_SNAPSHOT_SAVED`, 35 `TRACKED`, 34 `DISCOVERED`, 11 `HISTORICAL_RECORD_UPDATED` |
| Model artefacts | 6, all `candidate` (none active) |
| Calibration rows | 8, all `candidate` |

The selector (`market_intelligence.v1`) and its integration into the production
prediction path and Telegram replies already existed from the earlier work. This
part audited what was really implemented market by market, closed the gaps it
found, and measured the whole strategy.

---

## 2. Football market capability matrix

Statuses: **IMPLEMENTED** (prediction + probability + settlement + evidence),
**PARTIALLY_IMPLEMENTED**, **UNAVAILABLE**.

| Market | Prediction | Probability | Training features | Grading | Evidence / evaluation | Status |
| --- | --- | --- | --- | --- | --- | --- |
| 1X2 (home/draw/away) | yes | scoreline grid + Elo blend | attack/defence strengths, home/away base rates | regulation goals | backtest + ledger + competition scope | IMPLEMENTED |
| Double chance (1X, X2, 12) | derived from the same 1X2 distribution | exact sum of 1X2 | inherits 1X2 | regulation goals | backtest + ledger | IMPLEMENTED |
| Total goals O/U 0.5 | **added this part** | same grid | same strengths | match goals | backtest (new) | IMPLEMENTED |
| Total goals O/U 1.5 / 2.5 / 3.5 / 4.5 / 5.5 | yes | same grid | same | match goals | backtest + ledger | IMPLEMENTED |
| BTTS yes/no | yes | same grid | same | match goals | backtest + ledger | IMPLEMENTED |
| Team goals O/U 0.5 / 1.5 / 2.5 (home and away) | yes | same grid | same | match goals | backtest + ledger | IMPLEMENTED |
| Correct score | only a top-5 list, no per-selection probability | grid exists | same | `grade_scoreline` exists, never settled | not selectable | PARTIALLY_IMPLEMENTED |
| Corners O/U | no model | `cards_market`-style Poisson only | **no corner history** | `grade_statistical_markets` exists, never used by the ledger | none | UNAVAILABLE |
| Cards O/U | no model | `poisson_model.cards_market()` exists, never called | **no card history** | grading path exists, never used | none | UNAVAILABLE |
| Half-time result | no | — | **no half-time features** (HT scores only arrive in live provider payloads) | — | — | UNAVAILABLE |
| Half-time goals | no | — | same | — | — | UNAVAILABLE |
| LIVE 1X2 / DC / O/U 1.5–3.5 / BTTS | yes (`live_model`) | remaining-time grid + current score | pre-match strengths + clock + score | via stored snapshot markets | 0 production LIVE snapshots | IMPLEMENTED (local runtime); production UNVERIFIED |
| LIVE team goals | no | — | — | — | — | UNAVAILABLE (by design; PRE_MATCH and LIVE stay separate) |

Basketball, unchanged by this part: moneyline **IMPLEMENTED** (23 settled
production fixtures), total points 224.5 **IMPLEMENTED**, spreads/quarters
**UNAVAILABLE**.

The distinction the assignment insisted on is preserved: a market being settlable
in a grading helper is not the same as a market having a model. Corners, cards,
half-time and correct score have grading code fragments but no prediction model
and no historical inputs, so they remain unavailable and are not selectable.

---

## 3. What changed in this part

### 3.1 Total goals 0.5 line

`poisson_model.market_probabilities()` now derives `over_0_5` / `under_0_5` from
the **same normalized scoreline grid** as every other total, so it can never
disagree with the 1.5 line or with 1X2. The line flows through:

* `probability_validation.validate_market_combinations()` — new monotonicity rule
  (`over_0_5 >= over_1_5`) and O/U pair normalization;
* `market_grading.grade_over_under()` — 0.5 settled on match goals;
* `market_intelligence` — candidate extraction and inventory (`0.5–5.5`);
* `live_lifecycle._predicted_selection()` / `_settle_football()` — already
  line-aware, so no change was needed there.

One consequence to state plainly: the ledger grades the *strongest* selection of a
market, so for total goals it will now usually grade `over_0_5` (the highest
probability line). That is consistent with "strongest selection", but it is not
informative — 0.5 is close to its own base rate. The selector therefore never
recommends it (§5.2), and the per-line evidence in `market_intelligence` still
evaluates every line, so the 0.5 line does not crowd out the informative lines
from the evidence report. LIVE totals are unchanged (1.5–3.5).

### 3.2 Selector output completeness

Every `select_best_market()` result now carries, in addition to the existing
evidence block:

* `competition` (the league id the evidence was scoped to),
* `model_version` (the artefact/version that produced the probabilities),
* `data_completeness` (which model distributions the prediction actually carried,
  and their ratio),
* `rationale` (one sentence built only from measured numbers),
* `abstention_reason` and `abstention_detail` (counts per rejection code) when no
  market qualifies.

`attach_market_selection()` passes the model version through, and the immutable
snapshot keeps the whole selection inside `confidence_json.market_selection`
(existing behaviour, now with the richer payload).

### 3.3 Two defects found and fixed

1. **A certainty that loses crashed evidence scoring.** `market_intelligence`
   and the new backtest both clipped probability at 1.0, then computed
   `log(1 - p)` for a lost selection — `log(0)`. Both now clip at `1 - 1e-12`, so a
   “100%” pick that loses is *recorded* as a loss instead of raising.
2. **A scheduled match was logged as an interrupted one.** The live monitor
   classified any non-in-play, non-finished payload as `interrupted`, so five
   not-yet-started fixtures (status `NS`) produced
   `live_monitoring_interrupted` events at 14:47 UTC. `classify_non_play()` now
   separates `finished` / `interrupted` (PST, CANC, ABD, AWD, WO, SUSP, INT) /
   `scheduled` (NS, TBD); waiting for kick-off writes no event. The five already
   written rows are append-only history and were **not** rewritten.

### 3.4 New module: `multi_market_backtest.py`

A chronological, leakage-free evaluation of every supported football market and
of the selection strategy itself, on the full historical corpus rather than the
small production ledger. See §5 for the measured output.

---

## 4. How the evaluation avoids leakage

1. `validation_report.load_rows()` reads completed results strictly before an
   explicit cutoff; `model_training.build_dataset()` freezes them (same rejection
   rules, same fingerprint as training).
2. The last 40% of chronological rows are split into five contiguous blocks. For
   each block the model is fitted on **every match before that block's first
   kickoff** and predicts only the block.
3. All markets come from `poisson_model` and are settled by `market_grading` —
   the production code paths, not a reimplementation in the test.
4. The selection strategy is replayed in kickoff order. A fixture joins the
   evidence pool only **after** its own selection has been made, so a prediction
   can never see its own result or a later kickoff.
5. The gate, confidence grades and rank key are `market_intelligence`'s own
   (`confidence_grade`, `MIN_SAMPLES=30`, `MODERATE_LIFT=0.03`,
   `MIN_SELECTION_PROBABILITY=0.50`, rank by Wilson lower bound on lift). This
   measures the shipped strategy, not a variant.

Honest limitations, stated up front:

* The frozen dataset carries a final score but not the regulation/extra-time
  split, so this replay settles 1X2 and double chance on the stored final score.
  Production grading does distinguish 90-minute and 120-minute markets.
* Selection evidence starts empty inside the evaluation window, so the first
  fixtures of each fold must abstain. That is the real out-of-sample cost.
* The 0.5 line was added in this part, so no production ledger row has settled it
  yet; the backtest is its only evidence so far.

---

## 5. Measured multi-market backtest (production history, read-only)

Command (production DSN from the untracked `.api_cache/neon_prod.env`, never printed):

```
.venv/bin/python .api_cache/part4_run_backtest.py
# -> multi_market_backtest.walk_forward_markets("football", cutoff=now, folds=5, eval_fraction=0.40)
```

Dataset: **24,954** completed football fixtures (25,122 read, 25,064 settled, 110
duplicate fixtures rejected), window **2018-09-06 → 2026-12-03**, 5 folds,
**9,429** out-of-sample fixtures actually scored, 552 skipped because a team was
unseen by its fold's fit.

### 5.1 Per-market performance (each market's own highest-probability selection)

| Market | Samples | Accuracy | Log loss | Brier | ECE |
| --- | --- | --- | --- | --- | --- |
| 1X2 | 9,429 | 0.5217 | 0.7143 | 0.2410 | 0.0447 |
| Double chance | 9,429 | 0.7819 | 0.6744 | 0.1691 | 0.0294 |
| Total goals O/U (0.5–5.5) | 9,429 | 0.9506 | 0.2380 | 0.0472 | 0.0086 |
| BTTS | 9,429 | 0.5582 | 0.9064 | 0.2565 | 0.0708 |
| Team goals O/U | 9,429 | 0.8749 | 0.6722 | 0.1116 | 0.0338 |

Notable individual selections (n ≥ 200): `over_0_5` 94.99% (n=6,791),
`under_5_5` 95.73% (n=2,621), `away_under_2_5` 91.22% (n=3,222),
`home_or_draw` 82.00% (n=3,983), `home_or_away` 73.61% (n=3,479),
`btts:yes` 56.44% (n=7,679), `home_win` 54.47% (n=5,910), `away_win` 48.98% (n=3,418).

The 18 distinct `market:selection:line` segments are reported in full in the JSON
(`by_selection`).

### 5.2 The selection strategy on the same fixtures

| Metric | Selector | Incumbent 1X2 top pick |
| --- | --- | --- |
| Fixtures evaluated | 9,429 | 9,429 |
| Selections made | 8,741 | 9,429 |
| Correct | 6,219 | 4,919 |
| **Accuracy** | **71.15%** | 52.19% |
| 95% CI on accuracy | 70.19%–72.09% | — |
| Coverage | 92.70% | 100% |
| Abstention rate | 7.30% | 0% |
| Log loss | 0.7224 | 0.7143 |
| Brier | 0.1976 | 0.2410 |
| ECE | 0.0369 | 0.0447 |

Selected-market mix and accuracy:

| Market | Selected | Correct | Accuracy |
| --- | --- | --- | --- |
| Double chance | 7,108 | 5,135 | 72.24% |
| Team goals | 1,427 | 966 | 67.69% |
| 1X2 | 205 | 117 | 57.07% |
| BTTS | 1 | 1 | 100% (single example — not evidence) |
| Total goals | 0 | — | never eligible: no lift over its own base rate |

Rejection reasons over all candidate evaluations: `insufficient_evidence`
183,792, `evidence_lift_below_threshold` 57,759, `probability_below_floor` 20,506.

**The highest-probability market is not selected.** Total goals reaches 95%
accuracy but is never recommended, because 95% is also its unconditional base
rate — the gate requires a selection to beat its own base rate with a Wilson
lower bound, so an "easy" market with no discrimination cannot win the ranking.
That is the behaviour the assignment asked for: not “sort by probability”.

### 5.3 Fold-by-fold (stability over time)

| Fold | Train | Test | Scored | Selected | Abstained | Selected accuracy |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 14,955 | 1,996 | 1,869 | 1,647 | 222 | 75.41% |
| 2 | 16,967 | 1,996 | 1,978 | 1,866 | 112 | 69.02% |
| 3 | 18,964 | 1,996 | 1,846 | 1,739 | 107 | 72.28% |
| 4 | 20,951 | 1,996 | 1,996 | 1,869 | 127 | 67.04% |
| 5 | 22,953 | 1,997 | 1,740 | 1,620 | 120 | 72.78% |

Every fold's training window ends before its test window starts; the module raises
if that invariant is ever violated.

Selector calibration is close to the diagonal, which is why its accuracy is
believable rather than lucky: the 0.5–0.6 bucket predicted 55.3% on average and
won 57.6%; the 0.6–0.7 bucket predicted 65.0% and won 64.1% (full buckets and ECE
in the JSON).

### 5.4 Competition-specific results

Selector accuracy by competition (selected / correct):

| League | Selected | Accuracy |
| --- | --- | --- |
| 88 (Eredivisie) | 1,028 | 75.19% |
| 94 (Primeira Liga) | 807 | 74.60% |
| 39 (Premier League) | 1,016 | 74.31% |
| 135 (Serie A) | 1,085 | 72.90% |
| 140 (La Liga) | 1,086 | 71.36% |
| 78 (Bundesliga) | 1,206 | 69.98% |
| 61 (Ligue 1) | 932 | 68.67% |
| 2 (UEFA Champions League) | 660 | 66.06% |
| 5 (UEFA Europa League) | 262 | 65.27% |
| 3 (UEFA Europa Conference) | 559 | 64.04% |
| 4 (Copa Libertadores) | 88 | 76.14% |
| 1 (World Cup) | 12 | 58.33% |

Weak segments are visible rather than averaged away. Per-market, per-competition
detail (e.g. Bundesliga BTTS Brier 0.2536 / log loss 1.2457, Champions League 1X2
49.89%) is in the JSON `by_market_by_competition` block. The two UEFA cup
competitions and the World Cup are the weakest selector segments and should not be
treated like the top-five leagues.

### 5.5 What the 71% does and does not mean

* It is **out-of-sample, chronological and verified**: 8,741 selections across
  9,429 unseen fixtures, scored against real final scores with production
  settlement rules.
* It is not a small high-probability subset: coverage is 92.7%, abstention 7.3%,
  and no fixture contributes more than one selection.
* It is **not** the LIVE accuracy, and it is not the accuracy of the current
  production ledger (79 rows, see §6). PRE_MATCH historical evidence does not
  establish LIVE performance.
* The margin over the incumbent (71.15% vs 52.19%) is large because double chance
  and team-goal totals are structurally easier than 1X2; the gate's job is to
  refuse the ones that are only easy *relative to their own base rate*.

---

## 6. Production ledger evidence (as it actually stands)

`market_intelligence.report()` on the live database (read-only):

* 79 grading-ledger rows, all `WON`/`LOST`, across 33 football fixtures and 23
  basketball fixtures.
* Every football segment has fewer than the 30 settled examples the gate
  requires (largest: `home_win` 8, `home_or_draw` 7, `btts:yes` 6).
* Therefore the production selector **abstains on 100% of fixtures** today
  (`coverage 0.0`, `abstention_rate 1.0`) — the intended behaviour, not a
  failure.
* The incumbent 1X2 path on the same 33 football fixtures: 19/33 = **57.58%**.

This is the honest production picture: the selector's evidence floor is 30
settled examples per segment and production has not accumulated enough settled
predictions yet. The 70% objective is demonstrated only by §5's unseen-sample
result, not by the ledger.

---

## 7. Part 3 LIVE production verification — still UNVERIFIED

Executed during a real window (2026-12-04, 14:47 UTC):

1. Provider probe (ESPN public scoreboards): soccer 62 events, **4 in play**
   (Saudi Pro League, two U17 World Cup matches, Indian Super League); NBA 3
   events, 0 in play.
2. The four in-play fixtures are **not** in the tracked/eligible competition set
   (`39,140,135,78,61,88,94,4,5` and the rest of the audited eligible list).
   Adopting them would break competition eligibility, so they were not adopted.
3. Bounded production monitor (`live_lifecycle.monitor(limit=5)`):
   `considered 5, live_observations 0, inplay_snapshots 0, finished_detected 0`.
   No tracked fixture was in play.
4. Production state was unchanged by the run: ledger 79→79, snapshots 223→223,
   observations 33→33, LIVE snapshots still 0.
5. The only database writes were five `live_monitoring_interrupted` events for
   scheduled (`NS`) fixtures — a misclassification fixed in this part (§3.3).
   Those five rows are left as-is; the fix prevents further ones.

**Blocker, stated exactly:** no fixture in a tracked eligible competition was in
play during the execution window, and the nearest tracked fixture in the
lifecycle table kicks off on **2026-12-14**. Production LIVE prediction,
observation, snapshot and LIVE grading therefore remain **UNVERIFIED**, exactly as
before this part. The LIVE code path itself was validated earlier against genuine
in-play inputs in isolation (Part 3 report, §7) and the full suite still covers
it; that is local-runtime evidence, not production evidence.

To complete it: run `python main.py --autonomous live` during a window when a
tracked eligible fixture is in play. No recurring schedule was activated.

---

## 8. Database and model safety

* **No schema change, no migration, no truncation, no rebuild, no backfill, no
  re-grading.** The backtest is read-only.
* Production writes this part: exactly 5 `lifecycle_events` rows from the bounded
  monitor run (the `NS` classification above). No prediction, snapshot, grading or
  observation row was added, updated or deleted.
* Model artefacts unchanged: football `football-2026-12-04-r2-7fd5ebc482` and
  basketball `basketball-2026-12-04-r2-7a1fbbc605` both remain `candidate`.
  Nothing was promoted because multi-market code exists.
* Rejected calibrators remain inactive.
* The basketball candidate's earlier finding is preserved: it did not beat the
  incumbent on accuracy or log loss.

---

## 9. Telegram

* The normal prediction reply already renders the selected best market
  (`format_prediction_concise`: fixture, best market, selection, probability,
  confidence, historical accuracy with n and 95% CI) and the detailed formatter
  keeps the full breakdown.
* `/live` still reports persisted live state and recent verified results only.
* `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` are still absent from this
  environment, so **delivery is UNAVAILABLE**; only the formatters were exercised.

---

## 10. Verification commands and outcomes

```
# focused new tests (multi-market derivation, settlement, gate, ranking,
# chronological walk-forward, abstention, payload completeness)
env -u REQUIRE_NEON -u NEON_DATABASE_URL .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_multi_market_prediction.py
# 20 passed

# market/selector, prediction engine, main, snapshots, Part 3 live tests
env -u REQUIRE_NEON -u NEON_DATABASE_URL .venv/bin/python -m pytest -q \
  -p no:cacheprovider tests/test_poisson_model.py tests/test_market_grading.py \
  tests/test_market_intelligence.py tests/test_prediction_engine.py \
  tests/test_phase3_football.py tests/test_main.py \
  tests/test_backtest_market_integration.py tests/test_prediction_snapshots.py \
  tests/test_live_part3.py
# 139 passed (before the new file); 52 passed re-run with it

# full suite
env -u REQUIRE_NEON -u NEON_DATABASE_URL -u API_FOOTBALL_KEY -u API_BASKETBALL_KEY \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/
# 1023 passed, 8 skipped in 210s

# production multi-market backtest (read-only)
.venv/bin/python .api_cache/part4_run_backtest.py     # §5
# production selector report (read-only)
.venv/bin/python .api_cache/part4_mi_report.py        # §6
# bounded production live monitor
.venv/bin/python .api_cache/part3_prod_run.py monitor 5   # §7
```

The 20 new tests cover: 0.5-line derivation from the same grid, double-chance /
1X2 agreement, totals monotonicity rejection, settlement of every market,
grading of the 0.5 line, evidence sample floors, calibrated lift versus raw hit
rate, ranking a reliable market above a higher-probability unreliable one,
abstention, the probability floor, chronological leakage-freedom, per-market
independent scoring, coverage/abstention accounting, first-fixture abstention,
unsupported sport, selector payload completeness, and the certainty-that-loses
log-loss case. The live test file additionally pins `classify_non_play`.

---

## 11. Remaining blockers and limitations

1. **Production LIVE remains UNVERIFIED** — no tracked eligible fixture was in
   play in the window; nearest is 2026-12-14. See §7.
2. **Production selector evidence is below threshold** (largest football segment
   n=8 of 30), so production recommendations abstain by design. The backtest is
   the only large-sample evidence and it is historical, not live.
3. **Corners, cards, half-time markets and correct score are not modelled.** They
   need historical corner/card/half-time coverage and a dedicated model before
   they can be predicted, graded and selected. Adding them because arithmetic is
   possible would be fabricating markets.
4. **Backtest settlement granularity**: the frozen dataset has no
   regulation/extra-time split, so 1X2 and double chance in the replay use the
   stored final score. Cup ties decided in extra time are therefore scored on the
   wrong side of that distinction in this specific replay (production grading is
   correct).
5. **The 0.5 line has no production settlements yet**; it enters the ledger only
   for snapshots created after this change.
6. **Telegram delivery** remains untestable without credentials.
7. **PR #62 description cannot be updated from this environment** (private repo,
   no GitHub API token, `gh` absent). The paste-ready body is §12; the branch is
   pushed with `cloud_git`.

---

## 12. Paste-ready PR #62 description

**Title:** Provider-independent acquisition, validated models, live pipeline and multi-market selection

**Body:**

```
## Scope

This branch delivers four parts of work on top of main (262baa3). Each part is
documented in its own report in the repository, with measured results and
explicit limitations.

### Part 1 — Provider-independent acquisition
- Every approved source is classified independently by capability
  (discovery, status, score, clock, events, statistics, lineups, live features,
  final result); a scoreboard is never treated as proof of statistics.
- Observations are content-addressed (status + score + clock + period) so
  repeated polling cannot create duplicate observations or lifecycle events, and
  real state changes are still recorded.
- Postponed, abandoned, suspended and interrupted fixtures are never counted as
  completed; a terminal status observed directly is verified immediately instead
  of waiting for the post-kickoff timeout.
- A provider may be promoted from PARTIALLY_VERIFIED only by a genuine, fresh,
  in-play payload that proves specific fields; UNAVAILABLE providers are never
  bypassed (FotMob stays unavailable on 401, never retired).
- Cross-provider result disagreement is preserved and left unresolved, never
  graded. See ACQUISITION_ARCHITECTURE.md.

### Part 2 — Model validation and calibrators
- Two candidates trained and evaluated out of time with chronological splits:
  football-2026-12-04-r2-7fd5ebc482, basketball-2026-12-04-r2-7a1fbbc605.
- Walk-forward evaluation, competition-level gating, and a candidate-vs-incumbent
  comparison on identical fixtures.
- Result: neither candidate was promoted. The basketball candidate did not beat
  the incumbent on accuracy or log loss; that finding is preserved. Rejected
  calibrators stay inactive. Minimum settled-evidence floor of 30 kept.
- See PART2_MODEL_VALIDATION_2026-12.md.

### Part 3 — Live pipeline
- Five live-lifecycle defects fixed: duplicate observations, 3-hour terminal
  delay, basketball LIVE routing closed forever, no representation of conflicting
  results, and no Telegram live surface.
- Production run: 4 terminal fixtures detected and verified, ledger 68 → 79,
  historical records 29 → 33, repeat verify/grade produced 0 changes (idempotent).
- Telegram /live reads persisted state only. LIVE prediction validated with
  genuine in-play inputs in isolation (football HT 1-1 → draw 0.481, BTTS 1.000,
  over 2.5 0.632; basketball half 51-62 → away 0.824, under 0.807).
- Production LIVE observation/snapshot remains UNVERIFIED: no tracked eligible
  fixture was in play during the windows available. See PART3_LIVE_PIPELINE_2026-12.md.

### Part 4 — Multi-market prediction, selection and measurement
- Added the total-goals 0.5 line, derived from the same normalized scoreline grid
  as every other market, and carried it through validation, grading, selector
  candidates and inventory.
- Selector output now records competition, model version, data completeness,
  evidence-based rationale, abstention reason and rejection counts, in addition
  to the existing evidence block (sample count, base rate, lift, Wilson bound,
  ECE, scope).
- Fixed two defects: a probability of exactly 1.0 that lost crashed log-loss
  scoring (now clipped and recorded as a loss), and a not-yet-started match was
  logged as an interrupted one (now classified as scheduled).
- New multi_market_backtest.py: chronological, leakage-free walk-forward scoring
  of every supported market and of the shipped selector, fitted only on matches
  before each fold's first kickoff, settled with the production grading rules.

Measured on 24,954 completed football fixtures (2018-09 to 2026-12), 9,429
out-of-sample fixtures, 5 folds:

Per-market (each market's highest-probability selection):
- 1X2: 52.17% accuracy, log loss 0.7143, Brier 0.2410, ECE 0.0447
- Double chance: 78.19%, 0.6744, 0.1691, 0.0294
- Total goals: 95.06%, 0.2380, 0.0472, 0.0086
- BTTS: 55.82%, 0.9064, 0.2565, 0.0708
- Team goals: 87.49%, 0.6722, 0.1116, 0.0338

Selection strategy vs incumbent on identical fixtures:
- Selector: 8,741 selections, 71.15% accuracy (95% CI 70.19–72.09%), coverage
  92.70%, abstention 7.30%, Brier 0.1976, ECE 0.0369
- Incumbent 1X2 top pick: 52.19% accuracy, Brier 0.2410
- Selected mix: double chance 7,108 @ 72.24%, team goals 1,427 @ 67.69%, 1X2 205
  @ 57.07%. Total goals is never selected: its 95% accuracy equals its own base
  rate, so it has no lift to rank on.
- Fold accuracies: 75.41 / 69.02 / 72.28 / 67.04 / 72.78%.
- Weakest segments are reported, not hidden: UEFA cup competitions 64–66%,
  Bundesliga BTTS log loss 1.2457.

Production ledger today: 79 rows (33 football fixtures). Every segment is below
the 30-example floor (largest n=8), so the production selector abstains on 100%
of fixtures by design; the incumbent 1X2 path is 57.58% on those 33.

### Safety
- No model promoted; both candidates remain candidate. No calibrator activated.
- No schema change, no rebuild, no backfill, no re-grading. The only production
  writes were five lifecycle events from a bounded monitor run (a scheduled-match
  misclassification fixed in the same commit; the rows are left as history).
- PRE_MATCH and LIVE remain separate; no PRE_MATCH prediction is relabelled LIVE.

### Remaining blockers
- Production LIVE observation/snapshot/grading still unverified: no tracked
  eligible fixture in play during the window (nearest 2026-12-14).
- Production selector evidence below threshold until enough predictions settle.
- Corners, cards, half-time markets and correct score are unmodelled and
  unavailable (no historical inputs, no model).
- Telegram delivery untested: bot credentials absent from the environment.

Test suite: 1023 passed, 8 skipped.
```

---

## 13. Evidence labels for this part

| Claim | Label |
| --- | --- |
| Multi-market derivation, settlement, gate, ranking, leakage-freedom | Local runtime verified (tests + full suite) |
| Per-market backtest metrics and selector accuracy 71.15% | Production data, isolated walk-forward evaluation (read-only) |
| Production selector abstains (coverage 0) | Production verified (read-only report) |
| Production LIVE observations / snapshots / LIVE grading | **UNVERIFIED** (§7) |
| Corners / cards / half-time / correct score | UNAVAILABLE (no model, no inputs) |
| Telegram delivery | Blocked (no credentials); formatters only |
| PR #62 body update | Blocked (no GitHub API access); §12 is paste-ready |
