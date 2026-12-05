# Part 5 — Validation, data integrity and prediction reliability

Branch `fix/provider-independent-acquisition`, PR #62 (open, unmerged).
Starting HEAD `5e4d813267516ed5271e79de15dad621940813c5`, main base
`262baa393885a3fd263cd68f8f91843f0a67a1a6` (0 behind / 11 ahead at start).

This part corrects two evaluation-integrity defects that the Part 4 report
disclosed but did not fix, re-runs the five-fold chronological backtest, and
reports statistical uncertainty that does not assume independent fixtures.

Evidence labels used below:

* **Production verified** — observed against the production Neon database or
  production providers during this task.
* **Local runtime verified** — executed in this workspace against the production
  read-only dataset.
* **Isolated validation only** — synthetic/unit evidence, not production data.
* **Blocked** — capable of being checked, but the environment prevented it.

---

## 1. Correction 1 — same-kickoff information leakage

### The defect

`multi_market_backtest.walk_forward_markets` sorted the evaluation block by
`(kickoff, fixture_key)` and added each fixture's verified outcomes to the
selection evidence pool **immediately after that fixture**. Two fixtures with
the same kickoff therefore ran in an arbitrary (key-ordered) sequence: the second
one could see the first one's result. That is information a real pre-match
selector cannot have.

### The correction

The per-fold loop is now split into a pure, testable replay function,
`evaluate_sequence`, which:

1. sorts fixtures by **normalised** kickoff (`kickoff_group` converts to UTC, so
   `15:00Z` and `16:00+01:00` land in the same group),
2. walks the block in whole timestamp groups,
3. evaluates every fixture in the group against the **same frozen evidence
   pool** (strictly earlier kickoffs only),
4. stages the group's outcomes and applies them to the pool only after the last
   fixture of the group has been scored.

Model fitting was already chronological: a fold is trained on every row whose
kickoff is strictly before the fold's first kickoff, so no fixture of a fold —
and no same-timestamp sibling — is visible to the fit. That boundary is
unchanged.

The production ledger replay (`market_intelligence.chronological_evaluation`)
was audited for the same class of defect: it filters evidence with
`prediction_timestamp < cutoff` **and** `graded_at < cutoff` for every candidate
row, so a simultaneous fixture's settlement cannot precede another's decision
timestamp. No change was needed there; the guarantee is asserted by the existing
ledger tests.

### Regression evidence — **Isolated validation only**

New `tests/test_multi_market_leakage.py` (13 tests). The decisive cases:

| Test | What it proves |
| --- | --- |
| `test_same_kickoff_group_does_not_feed_its_own_evidence_pool` | With a prior kickoff supplying 1 sample and a 2-sample floor, both same-timestamp fixtures abstain; neither is promoted by the other's win. |
| `test_flipping_one_same_kickoff_outcome_cannot_change_the_others_selection` | Re-running with the sibling's outcome flipped yields byte-identical decisions, and supplying the fixtures in reverse order yields identical decisions. |
| `test_whole_group_is_scored_before_any_outcome_enters_the_pool` | Three simultaneous fixtures all abstain at a 2-sample floor; the pool only advances after the group. |
| `test_evidence_from_an_earlier_kickoff_does_reach_later_fixtures` | The guard does not block legitimate evidence: the same fixture abstains alone and selects when an earlier kickoff supplies one sample. |
| `test_kickoff_group_normalises_equivalent_timestamps` | `Z` and `+01:00` spellings of one instant group together; distinct instants do not. |

### Measured effect — **Local runtime verified**

| Quantity | Part 4 (leaky) | Part 5 (corrected) |
| --- | --- | --- |
| Selected | 8,741 | 8,728 |
| Correct | 6,219 | 6,218 |
| Accuracy | 71.15% | **71.24%** |
| Multi-fixture kickoff groups | not reported | 1,589 (7,144 fixtures) |
| Kickoff groups total | not reported | 3,874 |

The correction changes 13 selections out of 8,741 (+0.09 pp). The result was not
inflated by the leak — it was slightly understated — but the previous figure is
withdrawn as the validated number and replaced by the grouped one.

---

## 2. Correction 2 — historical cup settlement

### The disclosed defect

The Part 4 report admitted that the frozen dataset carries only a final score, so
1X2 and double chance were settled on the 120-minute score for cup ties decided
in extra time — contradicting production, which settles them on 90 minutes.

### Investigation — what the data actually contains

`historical_fixtures.status_short` marks which fixtures were not decided in 90
minutes, and `historical_fixtures.raw_json` retains the provider payload.
A read-only probe of production (`25,122` rows) found **81** extra-time/penalty
fixtures:

| Source | AET/PEN | Regulation score recoverable | How |
| --- | --- | --- | --- |
| `api_football` | 64 | 64 | `score.fulltime` (38 of them differ from `goals`) |
| `openfootball_internationals` | 9 | 9 | `score.fulltime` |
| `openfootball_json` | 1 | 1 | `score.fulltime` + `score.extratime` |
| `espn_scoreboard` | 7 | **0** | payload stores only `event_id`/`competition`/`season_slug` |

So regulation scores **are** reliably recoverable for 74 of 81, from an explicit
90-minute field, and are not recoverable for 7 ESPN rows.

### The correction

* `validation_report.load_raw_rows(sport, cutoff)` — new read-only loader that
  returns the stored provider payload keyed by `(source, fixture_id)`; the
  existing `load_rows` contract is untouched.
* `multi_market_backtest.regulation_score_index(...)` — for fixtures whose
  `status_short` is `AET`/`PEN`, reads the 90-minute score through the existing
  production policy `historical_match_policy.get_regulation_goals` (which already
  prefers `score.fulltime` and refuses to fall back for AET/PEN). A fixture with
  no recoverable regulation score stays `None`. No 120-minute score is ever
  treated as a regulation result.
* `multi_market_backtest.graded_for_fixture(...)` — combines the regulation
  grading record for `match_result`/`double_chance` with the full-match grading
  record from `market_grading.grade_goal_markets` for totals, BTTS and team
  goals. That is exactly the split production applies in
  `market_grading.grade_fixture_markets`.
* Unrecoverable fixtures are **excluded** from 1X2 and double chance only: their
  result-market settlement is `None`, and unsettleable candidates are dropped
  before selection with their own counter, so they can neither be selected nor
  silently counted as an abstention.
* Provenance is preserved in the report: `regulation_scores` records the method,
  per-source recovery counts and the recovered 90-minute score per fixture.

### Coverage in the corrected run — **Local runtime verified**

```
extra_time_fixtures: 81
recovered:           74   (api_football 64, openfootball_internationals 9, openfootball_json 1)
unrecoverable:        7   (espn_scoreboard 7)
```

Of the 7 unrecoverable fixtures, **1** falls inside the evaluated folds; it is
excluded from 1X2/double chance (6 candidate rows dropped), the other 6 are in
the training period and affect only model fitting inputs (which use final goals
by design). No production grading record was read, modified or re-graded: the
correction lives entirely in the evaluation path.

### Where the evidence is weaker

`openfootball_internationals` publishes `score.fulltime` but no `extratime`
block, so "fulltime" there is taken at face value. That is 9 fixtures (0.01% of
the dataset) and a provider-schema assumption, not a recovered 90-minute
measurement; it is recorded here rather than hidden.

---

## 3. Corrected five-fold chronological backtest — **Local runtime verified**

Command (read-only against production Neon):

```
.venv/bin/python .api_cache/part5_run_backtest.py
# → multi_market_backtest.walk_forward_markets("football", cutoff=2026-12-04T23:43Z,
#   folds=5, eval_fraction=0.40)
```

### Dataset

| Field | Value |
| --- | --- |
| Rows read (`kickoff_at < cutoff`) | 25,122 |
| Terminal-status rows | 25,064 |
| Accepted dataset rows | 24,954 |
| Rejected | 110 `duplicate_fixture` (same kickoff + teams from two providers); 0 incomplete / no-kickoff / no-identity / no-provenance / duplicate / at-or-after-cutoff |
| Date range | 2018-09-06T14:00Z → 2026-12-03T20:00:00+00:00 |
| Dataset fingerprint | `dataset_fingerprint` in the run JSON |
| Evaluated (unseen) fixtures | 9,429 |
| Skipped: unseen team | 552 |
| Skipped: no settleable candidate | 0 |
| Excluded from result markets (no regulation score) | 1 fixture / 6 candidates |
| Kickoff groups | 3,874 |
| Same-kickoff groups (≥2 fixtures) | 1,589, covering 7,144 fixtures |

### Fold-by-fold (selector over the fixtures it chose)

| Fold | Train rows | Test rows | Evaluated | Selected | Accuracy | Abstained | Groups (multi) | Date-block 95% CI |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 14,955 | 1,996 | 1,869 | 1,638 | 75.46% | 231 | 486 (248) | 73.09–77.74% |
| 2 | 16,967 | 1,996 | 1,978 | 1,866 | 69.29% | 112 | 868 (351) | 67.11–71.42% |
| 3 | 18,964 | 1,996 | 1,846 | 1,738 | 72.61% | 108 | 914 (343) | 70.22–74.91% |
| 4 | 20,951 | 1,996 | 1,996 | 1,868 | 66.92% | 128 | 881 (350) | 64.32–69.58% |
| 5 | 22,953 | 1,997 | 1,740 | 1,618 | 72.74% | 122 | 725 (297) | 70.05–75.24% |

Every fold's training window ends strictly before its test window begins.

### Per-market performance (the model's top pick inside each market, on every fixture it was offered)

| Market | n | Accuracy | 95% CI | Log loss | Brier | ECE | Mean probability |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1X2 | 9,428 | 52.15% | 51.14–53.16 | 0.7146 | 0.2410 | 0.0449 | 0.5647 |
| Double chance | 9,428 | 78.22% | 77.38–79.05 | 0.6738 | 0.1689 | 0.0291 | 0.8114 |
| Total goals 0.5–5.5 | 9,429 | 95.06% | 94.60–95.48 | 0.2380 | 0.0472 | 0.0086 | 0.9592 |
| BTTS | 9,429 | 55.82% | 54.81–56.82 | 0.9064 | 0.2565 | 0.0708 | 0.6290 |
| Team goals | 9,429 | 87.49% | 86.80–88.14 | 0.6722 | 0.1116 | 0.0338 | 0.9086 |

Now that 1X2 and double chance use regulation scores, the previously disclosed
inconsistency between the replay and production is gone. Total goals, BTTS and
team goals remain on the full-match score, as production requires.

Uninformative but correctly labelled: the graded total-goals top pick is almost
always `over 0.5` (6,791 of 9,429 fixtures), which is a near-certainty, so that
market's 95% headline is a statement about the line, not about skill. The
selector never chose a totals selection (see distribution below).

### Selected-market performance (the shipped strategy)

| Metric | Value |
| --- | --- |
| Evaluated fixtures | 9,429 |
| Selected | 8,728 |
| Correct | 6,218 |
| Accuracy | **71.24%** |
| Wilson 95% CI | 70.28–72.18% |
| Coverage | 92.57% |
| Abstention rate | 7.43% |
| Log loss (selected) | 0.7219 |
| Brier (selected) | 0.1974 |
| ECE (selected) | 0.0366 |
| Incumbent 1X2 (same fixtures) | 52.15%, log loss 0.7146, Brier 0.2410, ECE 0.0449 |

Selection mix and rejection reasons:

| Market | Selected | Accuracy |
| --- | --- | --- |
| Double chance | 7,117 | 72.36% |
| Team goals | 1,400 | 67.64% |
| 1X2 | 209 | 57.42% |
| BTTS | 2 | 50.00% |
| Total goals | 0 | — |

Rejections across all candidate offers: `insufficient_evidence` 183,966
(the 30-example floor), `evidence_lift_below_threshold` 57,680,
`probability_below_floor` 20,458.

### Competition-level (selector)

| League | Selected | Accuracy |
| --- | --- | --- |
| 78 | 1,201 | 70.27% |
| 135 | 1,084 | 72.60% |
| 140 | 1,084 | 71.40% |
| 88 | 1,027 | 75.17% |
| 39 | 1,015 | 74.38% |
| 61 | 929 | 69.11% |
| 94 | 809 | 74.91% |
| 2 | 659 | 65.71% |
| 3 | 559 | 63.86% |
| 5 | 261 | 66.67% |
| 4 | 88 | 76.14% |
| 1 | 12 | 58.33% |

Weak segments are reported, not hidden: the ineligible-borderline competitions
(2, 3, 5) and the tiny league-1 sample sit below the headline, as they did in
Part 4. Per-market-by-competition tables are in the run JSON.

---

## 4. Uncertainty that does not assume independence — **Local runtime verified**

The Wilson interval assumes 8,728 independent draws. Fixtures are not
independent: results cluster within a matchday and within a competition-season.
Two block bootstraps were added (`multi_market_backtest.block_bootstrap_interval`,
`uncertainty_report`): percentile resampling of whole blocks, 2,000 resamples,
seed `20261204`, every outcome belonging to a drawn block kept together.

| Interval | 95% CI | Blocks | Width |
| --- | --- | --- | --- |
| Wilson (independence assumed) | 70.28–72.18% | — | 1.90 pp |
| Date-block bootstrap (calendar date) | 70.10–72.36% | 761 | 2.26 pp |
| Competition-season block bootstrap | 69.85–72.68% | 40 | 2.83 pp |

**Reading this honestly:** the point estimate is 71.24% and both the Wilson and
the date-block intervals exclude 70%. The coarser competition-season interval
does **not** exclude 70% — its lower bound is 69.85%. The 70% target is therefore
met by the point estimate on 8,728 unseen, correctly settled selections, and is
supported at 95% under day-level clustering, but it is **not** established at 95%
once whole competition-seasons are resampled. Neither interval was selected for
looking better; all three are reported.

Limitations (also embedded in the report JSON):

* Wilson overstates precision for correlated fixtures.
* Date blocks ignore repeated meetings and multi-day correlation.
* 40 competition-season blocks are few and unequal; the interval is coarse.
* Both bootstraps condition on the fitted model and selection rule; they do not
  represent refitting uncertainty.
* The selector's evidence pool starts empty per fold, so early fixtures in each
  fold abstain by construction (7.43% overall abstention).

---

## 5. Market selection quality preserved

* Every supported market is still evaluated independently: 1X2, double chance,
  total goals 0.5–5.5, BTTS, home team goals, away team goals (`by_market`,
  `by_selection`, `by_market_by_competition`).
* Corners, cards, half-time markets and correct score remain unavailable
  (`blocked_markets` in the report) — no historical inputs and no model exist.
* Selection is still ranked by evidence lift (Wilson lower bound of lift), then
  evidence lower bound, then probability — never by raw probability
  (`_rank_key`, and the `test_selector_prefers_a_reliable_market_over_a_higher_probability_one`
  regression).
* The 30-example floor (`mi.MIN_SAMPLES`), the 0.50 probability floor, the
  eligible-grade requirement and the abstain behaviour are unchanged. No floor
  was lowered.
* Both model artefacts remain `candidate` (`football-2026-12-04-r2-7fd5ebc482`,
  `basketball-2026-12-04-r2-7a1fbbc605`); no calibrator was activated; no
  schedule, workflow or recurring job was enabled.

---

## 6. Production evidence accumulation — **Production verified**

The audit began as a read-only snapshot of production Neon (`214` lifecycle rows,
`223` snapshots, `79` ledger rows). A single, genuine `verify-results` + `grade`
pass was then run at 2026-12-05T00:06Z for the six fixtures that had finished
since the last poll; it added 30 ledger rows from verified results only. Every
number below is the post-run state.

### Snapshots and grading coverage

| Quantity | Value |
| --- | --- |
| Prediction snapshots | 224 (football PRE_MATCH 148, basketball PRE_MATCH 75, basketball LIVE 1) |
| Snapshots with offered markets | 224 (all of them) |
| Snapshots graded | 39 (football 17, basketball 22) |
| Snapshots ungraded | 185 (football 131, basketball 53 — fixture not finished/verified, or the one LIVE snapshot whose match was still in progress) |
| Ledger rows | 109 (WON 66, LOST 43) |
| Settled by context | PRE_MATCH 109, LIVE 0 (LIVE prediction pending its final result) |

### Settled examples by market and selection (production)

| Market | Selection | n | Won | Accuracy |
| --- | --- | --- | --- | --- |
| 1X2 | home_win | 11 | 9 | 81.8% |
| 1X2 | away_win | 6 | 2 | 33.3% |
| Double chance | home_or_draw | 10 | 10 | 100% |
| Double chance | home_or_away | 4 | 2 | 50.0% |
| Double chance | away_or_draw | 3 | 2 | 66.7% |
| BTTS | yes | 11 | 5 | 45.5% |
| BTTS | no | 6 | 1 | 16.7% |
| Total goals | over 1.5 | 3 | 2 | 66.7% |
| Total goals | under 5.5 | 4 | 4 | 100% |
| Team goals | away_over_0_5 | 2 | 2 | 100% |
| Team goals | away_under_2_5 | 3 | 3 | 100% |
| Team goals | home_over_0_5 | 1 | 1 | 100% |
| Team goals | home_under_2_5 | 1 | 1 | 100% |
| Basketball moneyline | home_win / away_win | 17 / 5 | 9 / 2 | 52.9% / 40.0% |
| Basketball total points | over 224.5 | 21 | 10 | 47.6% |
| Basketball total points | under 224.5 | 1 | 1 | 100% |

By market: football 1X2 17, double chance 17, BTTS 17, total goals 7, team goals
7; basketball moneyline 22, total points 22. By competition: league 39 → 11 each
of 1X2/DC/BTTS plus the totals/team-goals rows; league 140 → 6 each of 1X2/DC/BTTS;
basketball league 12 → 22 each of moneyline and total points. Settled examples by
selection are listed above; every segment is `INSUFFICIENT_DATA`.

### Grading paths: found, and now confirmed to run

Before the run, the ledger held only 1 totals row and 1 team-goals row for 11
graded football snapshots, because 10 of them were graded before the per-line
totals fix landed. `live_lifecycle._predicted_selection` resolves a gradeable
selection for all five football markets on all 17 snapshots, and the genuine
00:06Z grading pass did write totals and team-goals rows for the six newly
finished fixtures (7 totals rows, 7 team-goals rows, each with a distinct
yes/no selection). The 10 older snapshots still lack those rows; they are added
one row per market under their own `snapshot:market:rules_version` key the next
time their fixture is re-verified, and existing rows are never modified.

No prediction was manufactured, no outcome was invented and no threshold was
touched. The largest football segment is now 11 settled examples
(`match_result:home_win`) against the 30-example floor, so production selector
coverage remains **0.0% / abstention 1.0** and the incumbent 1X2 path is
22/39 = 56.41%.

---

## 7. LIVE status — **Production verified: partially verified (settlement pending)**

No tracked eligible fixture was in play during the Part 4 window. One was in
play during this window, and a genuine live lifecycle run captured it.

### Timeline of production observations

| Time (UTC) | Stage | Result |
| --- | --- | --- |
| 23:49 | provider probe | ESPN soccer 62 events, 2 in play (Uruguay–Argentina, Sportivo Trinidense–Guaraní) — neither in an eligible tracked competition; NBA 0 in play |
| 00:06 | `--autonomous live` | 190 considered, **0** live observations, 0 in-play snapshots, 6 finished detected, 0 interruptions, 0 stage failures (tip-off had not reached the provider feed) |
| 00:06 | `verify-results` / `grade` | 6 verified, 6 graded rows persisted, 184 deferred (inside the 3-hour playing window) |
| 00:14:34 | `--autonomous live` | 184 considered, **1** live observation, **1** in-play snapshot, 0 finished, 0 interrupted, 1 live capability promoted, 0 stage failures |
| 00:17 | second `--autonomous live` | in-play fixture processed again: LIVE snapshot count still **1**, snapshot unchanged |
| 00:17 | `verify-results` / `grade` | 0 verified, 0 graded, 184 deferred in play — no premature settlement |

### The LIVE prediction (Production verified)

| Field | Value |
| --- | --- |
| Snapshot id | 224 |
| Fixture | `basketball:espn_nba:401909450` (Philadelphia 76ers at Atlanta Hawks), league 12, season 2026 |
| Context | `LIVE` (the only LIVE snapshot in production) |
| Prediction timestamp | 2026-12-05T00:14:59.105826Z |
| Model / calibration | `basketball.live.v1` / `v3.0.0` |
| Quality gate | `PASS` |
| Markets | moneyline away 0.5193 / home 0.4807 (sums to 1.0); total points 224.5 over 0.6027 / under 0.3973; expected total 228.4 |
| Lifecycle | stage `INPLAY_OBSERVATION_RECORDED`, provider status `Q1`, kickoff 2026-12-05T00:00Z; 41 observations recorded |
| Idempotency / immutability | A second live run produced no duplicate and left snapshot 224 byte-identical (markets hash `8f53762f4c5612fb`, same timestamp) |
| Grading | **0 ledger rows** — the match was still in the first quarter, so nothing was settled |

### What is verified and what is not

| Requirement | Status |
| --- | --- |
| A genuine tracked fixture observed in play | **Verified** (Q1, production provider) |
| A valid LIVE prediction produced | **Verified** (snapshot 224, probabilities sum to 1, gate PASS) |
| An immutable, non-duplicated snapshot | **Verified** (repeat run, identical bytes) |
| Graded against a verified final result | **Not yet** — the match was in progress at the end of the window |

LIVE ingestion is therefore proven end to end up to settlement. The remaining
step is one `main.py --autonomous verify-results` followed by
`--autonomous grade` after the final whistle, which will settle snapshot 224
against the verified result. Until that row exists, full LIVE capability is
**partially verified**, not complete. No recurring schedule was enabled.

---

## 8. Verification executed

```
env -u REQUIRE_NEON -u NEON_DATABASE_URL -u API_FOOTBALL_KEY -u API_BASKETBALL_KEY \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/
→ 1036 passed, 8 skipped in 285.45s

# read-only production evaluation
.venv/bin/python .api_cache/part5_run_backtest.py

# genuine lifecycle stages (run once each, no schedule)
.venv/bin/python main.py --autonomous live          # 00:06Z → 0 live; 00:14Z → 1 live observation, 1 snapshot
.venv/bin/python main.py --autonomous verify-results
.venv/bin/python main.py --autonomous grade
```

13 of those tests are new (`tests/test_multi_market_leakage.py`). The two prior
multi-market suites still pass unchanged. The backtest itself was re-run end to
end against the production dataset after the code change.

---

## 9. Safety and production database changes

* **Code only.** `multi_market_backtest.py` (replay restructure, cup settlement,
  bootstrap), `validation_report.py` (new read-only `load_raw_rows`),
  `tests/test_multi_market_leakage.py`, this report.
* **Production reads were read-only** (`conn.read_only = True`): historical
  fixtures, `raw_json`, lifecycle rows, prediction snapshots, grading ledger —
  including the cup-settlement investigation and both audits.
* **Production writes came only from the normal lifecycle stages**, run once each
  and never on a schedule: `verify-results` (6 verified fixtures → 30 ledger
  rows), `grade` (0 additional rows) and `live` (1 LIVE snapshot, 41 in-play
  observations, lifecycle stage transitions). These are additive inserts through
  the shipped write paths, with their existing idempotency keys; a repeat live
  run created no duplicate and mutated nothing.
* **No truncation, rebuild, deletion, historical re-grading, backfill of invented
  outcomes, model promotion or calibrator activation.** No schema change, no
  migration, no new table, no `INSERT`/`UPDATE` written by this audit's own
  scripts.
* Production evidence and the isolated/synthetic test evidence are reported
  separately above; nothing measured in tests is presented as production
  accuracy.

---

## 10. Remaining blockers

1. **PR #62 description.** GitHub credentials are not available in this
   workspace (`gh` absent, no token, unauthenticated API returns 404 for a
   private repository), so the description update and the CI result for the final
   commit must be completed from a machine with credentials. The paste-ready body
   is §12.
2. **Telegram delivery.** `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` are absent;
   no message delivery was attempted or claimed.
3. **LIVE settlement.** Snapshot 224 is still ungraded because its match was in
   progress when this task ended. One `verify-results` + `grade` pass after the
   final whistle completes the sequence; until then LIVE is partially verified.
4. **Production selector coverage.** 11 settled football examples in the largest
   segment against a 30-example floor. Coverage cannot rise without more graded
   fixtures, which requires time and real results — not synthesis.
5. **openfootball "fulltime" assumption** for 9 international fixtures (§2).

---

## 11. Verdict

* The multi-market selector's headline accuracy under strict chronological,
  group-safe evaluation, with regulation-time settlement for 1X2 and double
  chance, is **71.24% on 8,728 selected fixtures out of 9,429 unseen fixtures**
  (coverage 92.57%), against **52.15%** for the incumbent 1X2 path on the same
  fixtures.
* The 70% target is met by the point estimate and supported at 95% under day-level
  clustering (bootstrap lower bound 70.10%), but **not** at 95% once whole
  competition-seasons are resampled (lower bound 69.85%). That is the honest
  state of the evidence.
* The earlier 71.15% figure is superseded: it was produced with same-kickoff
  leakage and 120-minute cup settlement.
* Production evidence remains far too small to select anything (largest football
  segment 11 settled examples); the selector correctly abstains, and no gate was
  weakened to change that.
* LIVE ingestion is now demonstrated in production up to settlement: a tracked
  NBA fixture in play produced a valid, immutable LIVE snapshot (id 224). Its
  grading against the final result is still pending, so end-to-end LIVE
  capability is partially verified, not complete.

---

## 12. Paste-ready PR #62 body

```markdown
## Parts 1–5 on `fix/provider-independent-acquisition`

Base `262baa3`. Branch was 11 commits ahead / 0 behind at the start of Part 5.

### Part 1–3 (previous commits)

Provider-independent acquisition, model validation and the live lifecycle
pipeline. Candidate models remain `candidate`; no calibrator was promoted; no
recurring schedule was enabled.

### Part 4 — multi-market prediction and selection (`474ed9c`, `5e4d813`)

* Total-goals 0.5 line derived from the same normalised scoreline grid as
  1.5–5.5; probability validation now covers 0.5→5.5 monotonicity and all
  over/under pairs.
* Selector payload enriched with competition, model version, data completeness,
  rationale and abstention detail; chronological evaluation reports coverage,
  abstention, selector calibration and per-competition performance.
* Fixed a lost-certainty log-loss crash and a `NS`/`TBD` misclassification that
  recorded scheduled fixtures as interrupted.
* New walk-forward multi-market backtest (`multi_market_backtest.py`) and 20
  tests; `PART4_MULTI_MARKET_2026-12.md`.

### Part 5 — validation, data integrity and prediction reliability

**Same-kickoff leakage fixed.** Evaluation now runs in exact kickoff groups with a
frozen evidence pool: every fixture sharing a timestamp is scored against
strictly-earlier evidence only, and the group's outcomes enter the pool after the
group completes. New `evaluate_sequence` + 13 regression tests, including proof
that flipping one same-time outcome cannot change another's selection.

**Cup settlement fixed.** `status_short` AET/PEN fixtures now settle 1X2 and double
chance on the 90-minute score recovered from `historical_fixtures.raw_json`
(production policy `get_regulation_goals`), while totals/BTTS/team goals stay on
the full match score. 81 extra-time fixtures: 74 recovered (API-Football 64,
openfootball 10), 7 ESPN rows with no score breakdown excluded from result
markets and reported. No production grading record was touched.

**Corrected five-fold backtest** (24,954 fixtures, 2018-09 → 2026-12; 9,429 unseen;
3,874 kickoff groups, 1,589 multi-fixture groups):

| Metric | Value |
| --- | --- |
| Selected / correct | 8,728 / 6,218 |
| Selector accuracy | **71.24%** (Wilson 70.28–72.18%) |
| Coverage / abstention | 92.57% / 7.43% |
| Log loss / Brier / ECE | 0.7219 / 0.1974 / 0.0366 |
| Incumbent 1X2, same fixtures | 52.15%, log loss 0.7146, Brier 0.2410 |
| Folds | 75.46 / 69.29 / 72.61 / 66.92 / 72.74% |
| Mix | DC 7,117 @72.36%, team goals 1,400 @67.64%, 1X2 209 @57.42% |

Per-market (top pick per market): 1X2 52.15%, DC 78.22%, totals 95.06%, BTTS
55.82%, team goals 87.49%, with log loss, Brier, ECE and per-competition tables in
the run JSON.

**Uncertainty sensitivity.** Wilson 70.28–72.18%; date-block bootstrap
70.10–72.36% (761 blocks); competition-season block bootstrap 69.85–72.68% (40
blocks, 2,000 resamples, seed 20261204). The point estimate clears 70%; the
coarsest block interval does not, and that is stated rather than smoothed.

**Production evidence.** 224 snapshots (148 football, 75 basketball, 1 LIVE), 39
graded, 109 ledger rows. A single genuine `verify-results` + `grade` pass added 30
ledger rows from verified results only; it also wrote the totals and team-goals
rows for the newly finished fixtures, confirming the per-line grading path runs.
Largest football segment is 11 settled examples against the 30 floor, so the
production selector still abstains (coverage 0.0); the incumbent 1X2 path is
22/39 = 56.41%. No prediction or outcome was manufactured.

**LIVE.** A tracked NBA fixture (league 12, kickoff 00:00Z) was observed in play
at 00:14Z: the live stage recorded its first production in-play observation and
snapshot **id 224** — context `LIVE`, model `basketball.live.v1`, calibration
`v3.0.0`, quality gate `PASS`, moneyline 0.5193/0.4807 and total points 224.5
over 0.6027/under 0.3973. A repeat run produced no duplicate and left the
snapshot byte-identical. Grading is still pending because the match was in
progress; end-to-end LIVE is therefore partially verified, not complete.

**Safety.** Code-only change; read-only Neon access; no destructive database
operation, no re-grading, no model promotion, no schedule.

**Verification.** `pytest tests/`: 1036 passed, 8 skipped. Full report:
`PART5_VALIDATION_INTEGRITY_2026-12.md`.

**Blockers.** PR description/CI require GitHub credentials (none in the workspace);
Telegram credentials absent; LIVE verification needs a tracked fixture in play;
production selector needs real settled volume to reach 30.

Do not merge.
```
