# Part 2 — Model training, calibration and prediction improvement

Date: 2026-12-04
Branch: `fix/provider-independent-acquisition`
PR: [#62](https://github.com/johndeere77900-cyber/Football-agent-/pull/62) (open, base `main`)

Every claim below is labelled with how it was verified:

| Label | Meaning |
| --- | --- |
| **Production read** | Read-only query against the production Neon database |
| **Local runtime verified** | Code executed in this workspace against the production database, read-only except the additive candidate rows named in §12 |
| **Isolated validation only** | Executed against a throwaway SQLite database or synthetic fixtures |
| **Partially verified** | Only part of the claim is evidenced |
| **Blocked** | Could not be verified, with the exact blocker stated |

Nothing was promoted: no model artefact or calibrator changed from `candidate` to
`active`, no production schedule was enabled, and no historical row, snapshot or
graded ledger entry was modified or deleted.

---

## 1. What the current prediction implementation actually does

Verified by reading the code paths and by querying production (**Production read**).

| Question | Answer |
| --- | --- |
| Football model used by production | `prediction_engine.predict_from_features`: multiplicative Poisson (attack × opponent defence × base rate) over a scoreline grid. Elo is blended in at `ELO_BLEND_WEIGHT = 0.15` on the historical feature path. |
| Basketball model used by production | `basketball_model.predict_game`: `expected_home = (home_for + away_against)/2 + BASKETBALL_HOME_ADVANTAGE_POINTS`, `expected_away = (home_against + away_for)/2`, margin → probability through an erf sigmoid with `MARGIN_STD_DEV`. |
| Football features | Season goal ratios, recent-form ratios (`RECENT_FORM_MATCHES = 8`), head-to-head ratios (`HEAD_TO_HEAD_MATCHES = 6`), league average goals, Elo ratings, sample count. |
| Basketball features | Reconstructed per-team points for/against averages and match counts, league, home advantage constant. |
| Are they trained? | The *parameters* are learned by `model_training.fit_*_model`, but **production has no active artefact**: `model_artifacts` holds 0 active rows for either sport. Production therefore runs the feature pipeline (football) and the average-plus-constant path (basketball), i.e. hand-specified feature arithmetic, not a fitted model. |
| Where artefacts are stored | `model_artifacts` (version, sport, status, created_at, training_cutoff, dataset_fingerprint, params_json, metrics_json, parent_version, feature_version, notes). |
| How artefacts are loaded | `active_model.load_active(sport)` → `model_training.active_artifact(sport)` (`status = 'active'` only), then `active_model.football_features` / `basketball_points` convert the artefact into engine inputs. `main.py` (football) and `basketball_model.predict_game` (basketball) call it and fall back to the feature path when it returns `None`. |
| Model version in snapshots | `prediction_snapshots.model_version`; `main.py` stamps `model_version`/`model_source` from the artefact when one is used, otherwise the `config.MODEL_VERSION` label (`v3.0.0`). |
| How probabilities/confidence are produced | Raw Poisson/sigmoid probabilities → `probability_validation` → calibration layer → `uncertainty.calculate_uncertainty` → `quality_gate` → `prediction_contract`. Confidence label comes from `confidence.confidence_flag`, which is a **probability gap** rule (`CONFIDENCE_HIGH_GAP = 0.20`, `CONFIDENCE_MODERATE_GAP = 0.08`), not an empirical reliability measure. |
| Is a fitted calibrator loaded? | The loader exists (`calibration.load_active_calibrator` → `lifecycle_storage.get_active_calibration` → exact rebuild from frozen sample ids) but **no calibrator had ever been fitted**: `model_calibration_versions` was empty (**Production read**). Every snapshot recorded `calibration_status = UNAVAILABLE` with the static `config.CALIBRATION_VERSION` label. |
| Do training and production share feature logic? | No, and they could not: the trained artefact exposes per-team attack/defence (football) and offence/defence plus margin spread (basketball), which is a different parameterisation from the ratio-blend feature pipeline. `active_model` is the adapter that keeps both on the same engine once an artefact is active. |

Production state at the start of this task (**Production read**): `model_artifacts`
held exactly two `candidate` rows (2026-12-03) and zero `active`; `model_calibration_versions`
was empty; all 223 `prediction_snapshots` were `PRE_MATCH` with
`model_version = calibration_version = 'v3.0.0'`.

---

## 2. Candidates trained

Both candidates are genuine fitted parameter sets, registered as new
`model_artifacts` rows with `status = 'candidate'`. Nothing was overwritten: the
2026-12-03 rows remain untouched.

| | Football | Basketball |
| --- | --- | --- |
| Candidate ID | `football-2026-12-04-r2-7fd5ebc482` | `basketball-2026-12-04-r2-7a1fbbc605` |
| Sport / context | football / PRE_MATCH | basketball / PRE_MATCH |
| Training cutoff | 2026-12-04T00:00:00+00:00 | same |
| Dataset fingerprint | `7fd5ebc482…` (SHA-256 over fixture identities and scores) | `7a1fbbc605…` |
| Eligible rows | 24,953 | 9,603 |
| Rejected rows | 58 incomplete, 110 duplicate fixtures | 0 |
| Train / validation / holdout | 17,467 / 3,742 / 3,744 | 6,722 / 1,440 / 1,441 |
| Scored in validation / holdout | 3,528 / 2,792 (unseen teams abstain) | 1,435 / 1,436 |
| Feature schema | `football_poisson_strengths`: `league_home_goals`, `league_away_goals`, per-team `attack`/`defence`, `team_matches`, `competitions` | `basketball_offence_defence`: `league_average_points`, `home_edge`, per-team `offence`/`defence`, `margin_std_dev`, `team_matches` |
| Training parameters | 60 damped iterations, damping 0.5, 365-day half-life, geometric-mean normalisation | same |
| Preprocessing | Time-decay weights fitted only on the training window | same |
| Code identity | `TRAINING_RULES_VERSION = "r2"` embedded in the version string | same |
| Artifact location | `model_artifacts` row (params_json + metrics_json) | same |
| Integrity | version is derived from sport, date, rules version and dataset fingerprint, so the same data and rules reproduce the same id | same |

Training performance (fitted on the training window, **not** evidence of accuracy):

| | Football | Basketball |
| --- | --- | --- |
| Validation accuracy | 0.5167 | 0.5979 |
| Validation log loss | 1.0438 | 0.6689 |
| Validation Brier | 0.5996 | 0.4767 |
| Holdout accuracy | 0.5115 | 0.5306 |
| Holdout log loss | 1.0698 | 0.7141 |
| Holdout Brier | 0.6057 | 0.5176 |

The holdout columns are the single chronological final 15%; they are reported and
never used for model selection (`holdout_used_for_selection: false` in the artefact).

---

## 3. Leakage prevention

* **Point-in-time bounds.** A walk-forward fold fits only on rows whose kickoff is
  strictly earlier than the first fixture of the evaluation block. Each block
  asserts `leak_free` and raises rather than proceeding if a training row reaches
  the boundary.
* **No final results in PRE_MATCH inputs.** Training rows come from
  `historical_fixtures` (score + terminal status) and never enter the prediction
  inputs; the fixture being predicted only contributes identity, kickoff and
  league. The incumbent path builds every feature from `historical_features`
  snapshots computed with the same cutoff.
* **Duplicate fixtures.** `model_training.build_dataset` now rejects the same
  match stored under two provider ids: identical `(kickoff, canonical home,
  canonical away)` is kept once. This removed 110 duplicate football fixtures
  (25,063 → 24,953) that previously double-counted a result in the fit. Two legs
  on different kickoffs are preserved (tested).
* **Sport and context separation.** Football and basketball datasets, fits,
  artefacts and metrics are separate. Only PRE_MATCH is addressed here; LIVE
  feature requirements are unchanged and unverified (§11).
* **Preprocessing.** Time-decay weights and normalisation are computed only from
  the fit window; validation, selection and test windows are scored afterwards.
* **No shuffling.** Every split is chronological; the paired bootstrap only
  resamples residuals, never the split.

---

## 4. Candidate versus the existing production model

Method (`candidate_comparison.py`, **Local runtime verified**, read-only): for each
competition the latest evaluable season is scored in its final 100 fixtures (420
games for basketball). The candidate is fitted on every settled match strictly
before the block's first kickoff; the incumbent is the actual production code path
on the **same fixtures at the same decision timestamps**:

* football — `backtest._historical_prediction_for_fixture` →
  `prediction_engine.predict_historical_fixture` (ratio blend + Elo), uncalibrated;
* basketball — `basketball_model.predict_game` arithmetic on point-in-time
  reconstructed team averages. The fast evaluation path was checked against
  `predict_game` itself on 25 games: **maximum absolute difference 0.0**.

### Football — 518 fixtures, 12 competitions

| Metric | Candidate | Incumbent | Sample |
| --- | --- | --- | --- |
| Coverage | 1.000 (0 abstentions) | 1.000 | 518 |
| Accuracy | **0.5367** (95% CI 0.4936–0.5792) | 0.4865 (0.4437–0.5295) | 518 |
| Log loss | **1.0071** | 1.0372 | 518 |
| Brier | **0.5979** | 0.6243 | 518 |
| ECE | **0.0506** | 0.0831 | 518 |

Paired comparison on the identical 518 fixtures: mean log-loss delta
**−0.0301** in favour of the candidate, bootstrap 95% CI **−0.0675 … +0.0088**,
candidate better on 290 fixtures, incumbent better on 228. The interval crosses
zero, so this is **improvement in point estimates, not a statistically
established improvement**.

### Basketball — 420 games

| Metric | Candidate | Incumbent | Sample |
| --- | --- | --- | --- |
| Coverage | 1.000 | 1.000 | 420 |
| Accuracy | 0.6310 (0.5838–0.6757) | **0.6595** (0.6129–0.7032) | 420 |
| Log loss | 0.6443 | **0.6357** | 420 |
| Brier | 0.4518 | **0.4442** | 420 |
| ECE | **0.0184** | 0.0408 | 420 |

Paired delta **+0.0085** log loss (candidate worse), CI **−0.0091 … +0.0273**,
202 better / 218 worse. **No significant difference; the incumbent is not beaten.**
The candidate is, however, materially better calibrated (ECE 0.018 vs 0.041).

---

## 5. Chronological walk-forward stability

`walk_forward_backtest.py --folds 6 --eval-fraction 0.40` (**Local runtime verified**,
read-only), re-run today on the deduplicated dataset:

| | Football | Basketball |
| --- | --- | --- |
| Pooled evaluation fixtures | 9,070 | 3,829 |
| Candidate accuracy | 0.5245 | 0.6062 |
| Candidate log loss | 1.0191 | 0.6542 |
| Candidate Brier | 0.5918 | 0.4628 |
| Candidate ECE | 0.0362 | 0.0143 |
| Equal-strength baseline accuracy | 0.4396 | 0.5469 |
| Equal-strength baseline log loss | 1.0728 | 0.6898 |
| **Brier skill score vs baseline** | **+0.0880** | **+0.0682** |
| Fold accuracies | 0.528, 0.540, 0.494, 0.535, 0.535, 0.520 | 0.576, 0.618, 0.600, 0.624, 0.586, 0.633 |

Every fold beats the baseline for both sports. This establishes that the fitted
strengths carry real signal; it does not establish that they beat the incumbent.

---

## 6. Competition-level results and the weak competitions

Walk-forward, pooled, per competition (**Local runtime verified**):

| Competition | n | Accuracy | Log loss |
| --- | --- | --- | --- |
| 39 (Premier League) | 1,060 | 0.509 | 0.997 |
| 140 (La Liga) | 1,156 | 0.542 | 0.959 |
| 135 (Serie A) | 1,128 | 0.518 | 0.981 |
| 78 (Bundesliga) | 1,187 | 0.501 | 1.016 |
| 61 (Ligue 1) | 1,001 | 0.539 | 0.986 |
| 88 (Eredivisie) | 1,044 | 0.519 | 0.987 |
| 94 (Primeira Liga) | 860 | 0.550 | 0.938 |
| 2 (Champions League) | 680 | 0.582 | 0.976 |
| **3 (Europa League)** | 578 | 0.521 | **1.341** |
| **5 (UEFA Nations League)** | 274 | **0.401** | **1.415** |
| 4 (EURO) | 90 | 0.467 | 1.126 |
| 1 (World Cup) | 12 | 0.583 | 1.060 |

Head-to-head (latest season per competition) agrees on 3 and 5 being the weak
slices: competition 3 had only 5 gradeable fixtures in its latest season, and
competition 5 scored 0.500 accuracy / 1.1116 log loss against the incumbent's
0.407 / 1.1339.

### Diagnosis

`weak_competition_probe.py` (**Local runtime verified**) explains the pattern:

| Competition | Rows | Distinct teams | Median matches per team | Teams with <5 matches | Test coverage (unseen teams) |
| --- | --- | --- | --- | --- | --- |
| 3 | 2,088 | 463 | **5** | 219 | **0.611** |
| 5 | 660 | 128 | **8** | 1 | 1.000 |
| 2 | 1,911 | 300 | 7 | 110 | 0.660 |
| 39 (control) | 1,961 | 27 | 158 | 0 | 1.000 |

Cup and international competitions rotate teams faster than a strength estimate
can converge: competition 3 has 463 teams for 2,088 matches. With a
league-scoped fit those strengths are worse than the equal-strength baseline
(competition 3: 2.095 vs 1.045 log loss). The pooled production fit is better than
that, but still the weakest slice.

### Action taken

The football artefact now records a per-competition profile and declines
competitions that cannot support a strength estimate:

```
"competitions": {"39": {rows, teams, median_matches_per_team, eligible: true}, ...}
```

`active_model.football_features(..., league_id=…)` returns `None` for an
ineligible competition, so `main.py` keeps the historical feature path instead of
forcing a weak model. Current eligibility (**Local runtime verified**):
eligible = 39, 140, 135, 78, 61, 88, 94, 4, 5; **ineligible = 2, 3, 1**
(median matches per team 6, 4, 6). Competition 5 sits exactly on the threshold
(median 8) and is therefore still eligible — it is flagged here as **borderline**
and must be reviewed explicitly before any activation, because its pooled
walk-forward log loss (1.415) is the worst in the set.

---

## 7. Genuine probability calibration

The static `config.CALIBRATION_VERSION` label was **not** a calibrator. Real
calibrators were fitted, selected and tested on out-of-sample predictions from the
candidate model (`calibration_candidates.py`, **Local runtime verified / Isolated
validation only** for the engine application in §8):

* Split, per competition, chronologically: earliest ~50% fit, next ~25% method
  selection, final ~25% untouched test. The test outcomes were never available to
  the model that produced the test predictions nor to the calibrator fit.
* Methods compared on the selection block: multiclass Platt scaling (one logistic
  map per outcome) and temperature scaling (a single logit divisor). Isotonic is
  implemented and gated at ≥400 fit samples (not reached here).
* Distributions are renormalised after mapping; an unusable map returns no
  probability instead of a fabricated one.

| | Football | Basketball |
| --- | --- | --- |
| Fit / selection / test samples | 259 / 129 / 130 | 210 / 105 / 105 |
| Selection log loss — Platt vs temperature | **0.9849** vs 0.9988 | **0.7597** vs 0.8222 |
| Selected method | Platt (a,b per outcome) | Platt (a,b) |
| Test log loss, uncalibrated → calibrated | 0.9725 → **0.9910** | 0.6721 → **0.6903** |
| Test Brier | 0.5743 → 0.5907 | 0.4777 → 0.4911 |
| Test ECE | 0.0955 → 0.0972 | 0.1001 → **0.0983** |
| Accuracy | 0.5615 → 0.5538 | 0.5905 → 0.5810 |
| Decision | `no_material_improvement` | `no_material_improvement` |

**Result: genuine calibrators were fitted, but neither improves the independent
test block.** Football's fitted Platt map makes log loss, Brier and ECE slightly
worse; basketball gains 0.0018 ECE while losing log loss and Brier. The correct
decision is therefore **not to activate** them. The measured reason is that the
candidate probabilities are already close to calibrated on their own (pooled ECE
0.0506 football, 0.0184 basketball over the larger comparison sets) and a Platt
fit on ~200–260 fixtures mostly adds variance.

Fitted parameters are persisted in `model_calibration_versions`
(`evaluation_metrics_json` holds method, parameters, windows, sample counts,
selection/test metrics and the activation blocker), for example:

```
football   football-cal-offline-football-2026-12-04-r2-7fd5ebc482-2026-11-05-d8b3f13b73
           platt a,b: home (0.5834, 0.0661), draw (0.7592, -0.0140), away (0.7359, -0.2533)
basketball basketball-cal-offline-basketball-2026-12-04-r2-7a1fbbc605-2026-12-03-161fcb8b81
           platt a,b: home (1.2235, 0.1410), away (1.2235, -0.1410)
```

All are `status = 'candidate'`.

### Why activation is blocked

`calibration.rebuild_calibrator_from_version` reconstructs a promoted calibrator
exactly from the graded PRE_MATCH snapshots named in its frozen sample list. The
offline calibrators above were fitted on backtest predictions, not graded
production snapshots, so they cannot be rebuilt by that path — and the graded
cohort is far too small to fit a production calibrator at all (**Production read**):

| Sport | Verified graded PRE_MATCH samples | Platt minimum | Activatable |
| --- | --- | --- | --- |
| football | 10 | 20 (both outcomes required) | **No** — exact blocker: 10 samples |
| basketball | 19 | 20 | **No** — exact blocker: 19 samples |

That is the precise limitation, not a gate that was loosened or bypassed.

---

## 8. Confidence meaning

Confidence is still produced by `confidence.confidence_flag` (probability gap). It
is now honest about calibration state: the label is only described as calibrated
when `calibration_status = APPLIED`; otherwise the contract carries
`calibration_limitation = UNCALIBRATED_RAW_PROBABILITY` and the note that the
margin does not guarantee empirical calibration. No probability or confidence
label was inflated anywhere in this work.

Reliability of the primary pick on the out-of-sample comparison
(**Local runtime verified**), candidate model:

| Stated probability | Football n | Football observed | Basketball n | Basketball observed |
| --- | --- | --- | --- | --- |
| 0.0–0.4 | 50 | 0.400 | – | – |
| 0.4–0.5 | 139 | 0.446 | – | – |
| 0.5–0.6 | 132 | 0.508 | 197 | 0.558 |
| 0.6–0.7 | 77 | 0.571 | 143 | 0.671 |
| 0.7–0.8 | 56 | 0.679 | 61 | 0.721 |
| 0.8–1.0 | 64 | **0.734** | 19 | 0.789 |

Football is **over-confident above 0.8** (0.891 stated vs 0.734 observed, 64
samples): confidence at the top of the range must be read with that gap in mind
until a calibrator passes the independent test. Basketball's bands are close to
observed rates at every level.

---

## 9. Runtime integration

`candidate_integration_check.py` (**Local runtime verified**, read-only, no status change)
exercises the real functions with the candidate injected through the same loader
production uses.

Football (`prediction_engine.predict_from_features` with
`active_model.football_features`), fixture 1737197135, PL round 38:

```
feature_model_version : football-2026-12-04-r2-7fd5ebc482
model_source          : trained_artifact
raw match_result      : home 0.6521 / draw 0.1906 / away 0.1573   (calibration UNAVAILABLE)
calibrated            : home 0.5842 / draw 0.2385 / away 0.1773   (calibration APPLIED)
calibration_version   : football-cal-offline-football-2026-12-04-r2-7fd5ebc482-2026-11-05-d8b3f13b73
```

Basketball (`basketball_model.predict_game`, game 401859967):

```
model_source     : trained_artifact
model_version    : basketball-2026-12-04-r2-7a1fbbc605
expected points  : home 105.74 / away 110.71
raw moneyline    : home 0.3664 / away 0.6336   (UNAVAILABLE)
calibrated       : home 0.3707 / away 0.6293   (APPLIED)
```

Competition gate: the same artefact returns features for league 39 and `None` for
leagues 3, 2 and 1.

Fixed while verifying this path:

1. `calibration.apply_calibration_layer` stamped the static `config.CALIBRATION_VERSION`
   even when a real calibrator was applied. It now records the calibrator's own
   `calibration_version` (falling back to the config label when uncalibrated), so a
   snapshot can name the calibrator that produced its numbers.
2. `basketball_model.predict_game` passed only the calibrated markets to the
   safest-pick builder; a moneyline-only calibrator removed `total_points` and the
   call raised `ValueError` on every calibrated prediction. Calibrated markets are
   now overlaid on the raw ones.

Snapshot persistence (**Isolated validation only**, throwaway SQLite):
`storage.save_prediction_snapshot` stores and returns

```
model_version       football-2026-12-04-r2-7fd5ebc482
calibration_version football-cal-offline-football-2026-12-04-r2-7fd5ebc482-2026-11-05-d8b3f13b73
feature_version     v3.0.0
prediction_context  PRE_MATCH
```

Production snapshots themselves still carry `v3.0.0` for every existing row,
because nothing was promoted. No new production snapshot was written.

---

## 10. Reproduction

```bash
# 1. Out-of-sample head-to-head (read-only)
python candidate_comparison.py --per-competition 100 \
    --out compare_football.json --cache-records records_football.json      # football
python candidate_comparison.py --sport basketball --per-competition 420 \
    --out compare_basketball.json --cache-records records_basketball.json  # basketball

# 2. Walk-forward stability (read-only)
python walk_forward_backtest.py --folds 6 --eval-fraction 0.40 --out walk_forward.json

# 3. Train + register candidates, then fit calibrator candidates
python calibration_candidates.py  # library entry points: model_training.run_training,
                                  # calibration_candidates.fit_candidates

# 4. Fit calibrator candidates from the cached records and check the engine path
python calibration_candidates.py --records records.json --out calibrators.json
python candidate_integration_check.py --calibrators calibrators.json --out integration.json
```

All entry points take an explicit cutoff; none of them write to a historical
table, and only `model_training.save_artifact` /
`lifecycle_storage.save_calibration_version` insert new `candidate` rows.

---

## 11. Not verified / blocked

* **LIVE (in-play) modelling.** No in-play observations exist in production
  (29 `live_match_observations`, all `final_result`; 0 LIVE snapshots), so no LIVE
  candidate, feature set or calibrator was trained. PRE_MATCH and LIVE were kept
  separate and nothing was relabelled.
* **Market-level comparison beyond 1X2 / moneyline.** Cards, corners, spreads and
  player props remain unsupported claims; the 30-settled-example market-evidence
  floor is unchanged and was not lowered.
* **Activating a calibrator.** Blocked by the graded cohort size (10 / 19 vs a
  20-sample minimum).
* **Production promotion.** Deliberately not done; see §13.
* **CI.** Depends on the PR check run for the exact pushed commit (§15).

---

## 12. Production database changes

Additive only, all `status = 'candidate'`, nothing activated (**Local runtime verified**):

| Table | Rows added | Detail |
| --- | --- | --- |
| `model_artifacts` | 2 | `football-2026-12-04-r2-7fd5ebc482`, `basketball-2026-12-04-r2-7a1fbbc605` |
| `model_calibration_versions` | 2 (+ earlier iteration rows, all `candidate`) | football + basketball offline calibrators |

No existing row was updated, no row was deleted, no schema migration was needed
(the columns already existed), no historical fixture/game, snapshot, observation,
lifecycle event or grading ledger row was written, and no backfill was run.

---

## 13. Recommendation

**Do not promote either candidate, and do not activate any calibrator.**

| Candidate | Verdict | Reason |
| --- | --- | --- |
| `football-2026-12-04-r2-7fd5ebc482` | **Hold — promising, not yet justified** | Beats the incumbent on every pooled point estimate (accuracy +5.0 pts, log loss −0.030, ECE 0.051 vs 0.083) and beats the equal-strength baseline in all six walk-forward folds (BSS +0.088), but the paired 95% interval crosses zero and the top confidence band is over-confident (0.891 stated / 0.734 observed). |
| `basketball-2026-12-04-r2-7a1fbbc605` | **Reject for promotion** | Loses to the incumbent on accuracy (0.631 vs 0.660), log loss (0.6443 vs 0.6357) and Brier; difference is not significant but there is no evidence of improvement. Its calibration is better (ECE 0.018 vs 0.041), which is the one reason to keep it as a candidate. |
| Football calibrator | **Reject** | Independent test log loss 0.9910 vs 0.9725 uncalibrated. |
| Basketball calibrator | **Reject** | Independent test log loss 0.6903 vs 0.6721; ECE gain 0.0018 does not offset the loss. |

### What would justify a promotion proposal

1. A wider football evaluation: all gradeable fixtures across at least two seasons
   per competition (the current study uses the final 100 per competition), so the
   paired interval can exclude zero.
2. A decision on competition 5: either exclude it from the artefact's eligible set
   or demonstrate that its 1.415 pooled log loss is stable and acceptable.
3. A calibrator fitted on ≥200 verified graded PRE_MATCH snapshots, passing an
   independent test block, then an explicit operator activation.

### Activation proposal (for the record — NOT applied)

If approved later, activation is one call per artefact and is reversible:

```
model_training.promote("football-2026-12-04-r2-7fd5ebc482")
model_training.promote("basketball-2026-12-04-r2-7a1fbbc605")
```

This flips the new row to `active` and the previous active row to `retired` in one
transaction; `active_model.clear_cache()` (or a 60 s TTL) picks it up. Prediction
snapshots then record the artefact version and `model_source = trained_artifact`.

### Rollback procedure

```
model_training.rollback("football", reason="...", expected_active_version="football-2026-12-04-r2-7fd5ebc482")
model_training.rollback("basketball", reason="...", expected_active_version="basketball-2026-12-04-r2-7a1fbbc605")
```

Rollback refuses if the active version is not the one named, restores the most
recently retired artefact, and leaves every snapshot untouched. For calibrators
the equivalent is `calibration.rollback_calibration(sport, scope, reason,
expected_active_version=…)`, which restores the recorded rollback reference after
verifying it is reproducible from its frozen sample list.

---

## 14. Validation run

```
env -u REQUIRE_NEON -u NEON_DATABASE_URL -u API_FOOTBALL_KEY -u API_BASKETBALL_KEY \
  .venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_candidate_comparison.py tests/test_walk_forward_backtest.py \
  tests/test_model_integration_and_performance.py tests/test_calibration_learning.py \
  tests/test_model_training.py tests/test_phase3_basketball.py \
  tests/test_basketball_backtest.py tests/test_prediction_engine.py \
  tests/test_prediction_snapshots.py tests/test_backtest_prediction_engine_integration.py
```

Result: **117 passed, 2 skipped**. New tests cover: abstention counting in
coverage, paired delta sign/significance, identical-fixture pairing, chronological
split honesty, insufficient-sample refusal, fitted calibrator before/after metrics,
temperature scaling, per-outcome normalisation, duplicate-fixture dedupe (and the
two-leg case), and the competition eligibility gate.

---

## 15. PR description (paste-ready)

The GitHub credentials needed to edit PR #62 were not available in this
environment (`gh` absent, no `GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_PAT`, no GitHub
integration connected), so the description below has to be pasted by hand. The
report above is the full record; this is the summary for the PR page.

```markdown
## What this does

Trains and registers genuine candidate models for football and basketball, shows
how they perform against what production actually runs (not against a baseline),
fits real probability calibrators, and makes the candidates usable through the
real prediction path — without promoting anything.

Production currently has **0 active model artefacts and 0 fitted calibrators**, so
every prediction comes from the hand-specified feature pipeline (football) and the
average-plus-constant path (basketball). This PR measures the candidates against
exactly those paths on identical fixtures.

## Candidates (registered, `status = candidate`)

| | Football | Basketball |
| --- | --- | --- |
| Version | `football-2026-12-04-r2-7fd5ebc482` | `basketball-2026-12-04-r2-7a1fbbc605` |
| Training rows | 24,953 | 9,603 |
| Validation log loss | 1.0438 | 0.6689 |
| Holdout log loss (untouched) | 1.0698 | 0.7141 |

## Candidate vs the existing implementation (identical fixtures, same timestamps)

| | Football (518) | Basketball (420) |
| --- | --- | --- |
| Accuracy cand / inc | **0.5367** / 0.4865 | 0.6310 / **0.6595** |
| Log loss cand / inc | **1.0071** / 1.0372 | 0.6443 / **0.6357** |
| Brier cand / inc | **0.5979** / 0.6243 | 0.4518 / **0.4442** |
| ECE cand / inc | **0.0506** / 0.0831 | **0.0184** / 0.0408 |
| Paired log-loss delta (95% CI) | −0.0301 (−0.0675 … +0.0088) | +0.0085 (−0.0091 … +0.0273) |

Football improves every pooled point estimate but the paired interval crosses
zero. Basketball does not beat the incumbent at all (it is only better calibrated).
**Neither candidate is promoted.**

Walk-forward (6 folds, expanding window): football BSS **+0.088**, basketball BSS
**+0.0682**, every fold above the equal-strength baseline.

## Calibration

Multiclass Platt and temperature scaling were fitted on out-of-sample predictions
(fit / selection / test split per competition), then tested on an untouched final
block:

* football: 0.9725 → 0.9910 log loss (worse) — **rejected**
* basketball: 0.6721 → 0.6903 log loss (worse), ECE 0.1001 → 0.0983 — **rejected**

Both are persisted in `model_calibration_versions` as `candidate` with their
parameters and evidence. Activation is additionally blocked by the graded-PRE_MATCH
cohort: 10 football / 19 basketball verified samples against a 20-sample minimum.

## Weak competitions

Competitions 3 (Europa League, 463 teams / 2,088 matches, median 5 matches per
team) and 5 (Nations League) are the weak slices (walk-forward log loss 1.341 and
1.415). The artefact now records a per-competition profile and declines
competitions it cannot support: `active_model.football_features(..., league_id=…)`
returns `None` for competitions 1, 2 and 3, so production keeps the historical
feature path instead of scoring them from noise.

## Fixes found while verifying

* duplicate fixtures stored under two provider ids were double-counted in training
  (110 football fixtures) — now deduplicated by `(kickoff, home, away)`, two legs
  on different kickoffs preserved
* the calibration layer stamped the static `config.CALIBRATION_VERSION` even when a
  real calibrator was applied — it now records the calibrator's own version
* `basketball_model.predict_game` raised `total_points market is missing` whenever
  only the moneyline was calibrated — calibrated markets are now overlaid on the
  raw ones

## Verification

`117 passed, 2 skipped` across `test_candidate_comparison`, `test_walk_forward_backtest`,
`test_model_integration_and_performance`, `test_calibration_learning`,
`test_model_training`, `test_phase3_basketball`, `test_basketball_backtest`,
`test_prediction_engine`, `test_prediction_snapshots`,
`test_backtest_prediction_engine_integration`.

Runtime evidence (`candidate_integration_check.py`, read-only): the production
prediction functions consume the candidate (`model_source = trained_artifact`,
`model_version = candidate`), apply a fitted calibrator (`calibration_status =
APPLIED`, calibrator version recorded), and a snapshot row written in an isolated
SQLite database carries both versions.

## Database changes

Additive only: 2 `model_artifacts` rows and 2 `model_calibration_versions` rows,
all `status = 'candidate'`. No schema migration, no update, no delete, no backfill,
no re-grading.

## Not done

No promotion, no calibration activation, no schedule change. LIVE modelling is
untouched (no in-play observations exist). Cards/corners/spreads/player props are
still not claimed. Full details and the rollback procedure are in
`PART2_MODEL_VALIDATION_2026-12.md`.
```
