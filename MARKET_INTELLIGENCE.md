# Market intelligence — evidence-based confidence and best-market selection

Selector version: `market_intelligence.v1`

This document records what the selector actually supports, how confidence is
derived, and what the production evidence currently allows. It is a record of
measured facts, not a claim that any market is reliable.

## 1. Supported market inventory

`market_intelligence.MARKET_INVENTORY` is the authoritative declaration.
"Produced" means the prediction model emits a probability. "Graded" means the
settled `prediction_grading_ledger` can record whether a predicted selection
won. "Eligible" means the selector may recommend it.

### Football

| Market | Produced | Graded | Eligible | Restriction |
|---|---|---|---|---|
| `match_result` (1X2) | yes | yes | yes | Settled on regulation goals (90 min). |
| `double_chance` | yes | yes | yes | Derived from the same regulation 1X2 distribution. |
| `over_under` (0.5–5.5) | yes | yes | yes | Settled on match goals (incl. extra time, excl. penalties). |
| `btts` | yes | yes | yes | Settled on match goals. |
| `team_goals` (0.5–2.5) | yes | yes | yes | Home/away lines settled on match goals. |
| `scoreline` (correct score) | yes | no | **no** | Exact-score markets are not picks; excluded by design. |
| `cards` | only with both teams' card inputs | no | **no** | No settlement path in the ledger; never fabricated. |

### Basketball

| Market | Produced | Graded | Eligible | Restriction |
|---|---|---|---|---|
| `moneyline` | yes | yes | yes | Final points incl. overtime; a draw is not a valid outcome. |
| `total_points` | yes | yes | yes | Single modelled line 224.5; final combined points. |
| `expected_points` | yes | no | **no** | Model context, not a bettable market. |

Spreads, player props and corners are **not** implemented and are not claimed.

### Grading wiring repaired in this change

Football `over_under` and `team_goals` were calculated by the model and
settleable by `market_grading`, but `live_lifecycle._predicted_selection()`
looked for a bare `over`/`under` key that football totals never store. As a
result no football total or team-goal row could ever enter the ledger. The
selection now reads the line-keyed totals (`over_2_5`, `home_over_1_5`, ...) and
settles them with the existing, unchanged settlement rules. This affects only
new grading; no existing ledger row or snapshot is modified.

## 2. Evidence and confidence methodology

Evidence is read read-only from
`prediction_grading_ledger (WON/LOST)` joined to `prediction_snapshots`.

* Segmented by **sport**, **market**, **selection**, **line** (for line-aware
  markets), **PRE_MATCH vs LIVE** and competition.
* PRE_MATCH and LIVE are never combined.
* A row is usable only when both its `prediction_timestamp` **and** its
  `graded_at` are strictly before the decision timestamp; the fixture being
  predicted is always excluded.
* One settled snapshot per fixture and context is counted, so repeated polling
  cannot inflate a sample.
* Competition-scoped evidence is used only at ≥ 50 settled fixtures; otherwise
  sport-wide evidence is used and the scope is reported.
* Raw hit rate alone never becomes a grade. Each segment is scored on **lift
  above its own unconditional base rate**: the same selection is evaluated
  against every settled fixture in that market, so an easy, high-hit-rate
  market (e.g. Under 5.5 goals) does not win by being easy.

Per segment the selector retains: settled samples, wins/losses, accuracy, 95%
Wilson interval, log loss, Brier score, Brier skill, base rate, lift, lower
confidence bound of lift, expected calibration error, 10-bucket calibration,
and the evidence cutoff (latest `graded_at` used).

### Thresholds (config.py, all overridable)

| Setting | Value | Meaning |
|---|---|---|
| `MARKET_EVIDENCE_MIN_SAMPLES` | 30 | Minimum settled predictions before any grade. |
| `MARKET_EVIDENCE_COMPETITION_MIN_SAMPLES` | 50 | Minimum for competition-scoped evidence. |
| `MARKET_MIN_SELECTION_PROBABILITY` | 0.50 | Probability floor for a recommendation. |
| `MARKET_EVIDENCE_MODERATE_LIFT` | 0.03 | Lower-bound lift for `MODERATE`. |
| `MARKET_EVIDENCE_HIGH_LIFT` | 0.10 | Lower-bound lift for `HIGH`. |
| `MARKET_MAX_CALIBRATION_ERROR` | 0.15 | ECE above this forces `LOW`. |
| `MARKET_ELIGIBLE_GRADES` | MODERATE, HIGH | Only these may be recommended. |

Grades: `INSUFFICIENT_DATA` (< minimum samples), `LOW`, `MODERATE`, `HIGH`.
A decision without a decision timestamp returns `INSUFFICIENT_DATA` with reason
`missing_decision_timestamp`.

## 3. Selection

`select_best_market()` evaluates every eligible market the model produced for
the fixture and ranks the survivors by the lower confidence bound of lift over
base rate, then interval width, then model probability. Probability is only a
tiebreak; it never ranks markets on its own. Non-eligible markets are listed in
`evaluated` with the reason they were excluded.

Statuses:

* `SELECTED` — exactly one market recommendation, with its evidence.
* `NO_STRONG_MARKET` — evidence exists but no market cleared the gates.
* `INSUFFICIENT_DATA` — no market has enough settled, point-in-time evidence.

Expected value is kept separate and is reported only when
`market_analysis` carries `odds_status = AVAILABLE` (fresh, correctly
timestamped odds). Probability alone is never presented as value.

### 3.1 Global ranking across every eligible fixture

Per-fixture selection answers "which market for this match".
`rank_selections()` (and `global_pick_ranking()` for callers that hold raw
fixtures) answers "which picks are strongest across the whole request".

* Input is the selector result the pipeline already produced for **every**
  eligible fixture: `select_best_market()` output, or the persisted
  `market_selection` read back from a snapshot. Within a fixture, one strongest
  market is chosen exactly as before; the ranking compares those winners.
* Only `SELECTED` results graded `MODERATE` or `HIGH` are ranked. The gate is
  not widened here: `MIN_SAMPLES`, `MARKET_ELIGIBLE_GRADES` and
  `MARKET_MIN_SELECTION_PROBABILITY` are the same values used per fixture.
* Order (`RANKING_CRITERIA`, highest first):
  1. evidence grade tier — `HIGH` before `MODERATE`;
  2. `lift_wilson_low` — lower 95% bound of accuracy minus the selection's own
     base rate;
  3. `accuracy_ci95` lower bound;
  4. settled samples, capped at 1000;
  5. model probability — **last tie-break only**.
  A pick can never win on a high probability alone. An easy market (Under 5.5)
  loses to a smaller edge on a harder market because lift, not hit rate, is
  ranked.
* Duplicates are removed: the same `fixture/market/selection/line` twice, and
  two selections of one market for one fixture. The stronger record is kept.
* A limit is honoured and reported. `limit=None` (an unrestricted `ALL`
  request) returns every qualifying pick. When a limit truncates the list the
  result carries `truncated: true`, `total_ranked` and `returned`, so a short
  list can never be presented as the whole population.
* Totals and reasons are explicit: fixtures considered, status counts
  (`SELECTED`, `NO_STRONG_MARKET`, `INSUFFICIENT_DATA`, `METADATA_MISSING`,
  `EVIDENCE_ERROR`), and the rejection reason counts copied from each fixture
  decision.
* Football and basketball keep their own sport label and are ranked together
  only inside the request that asked for both; the bot still answers each sport
  with its own ranking block.

## 4. Persistence

New prediction snapshots store the selector result inside the existing
`confidence_json` column under `market_selection` (selected market, selection,
line, model probability, historical grade, sample/accuracy/CI/lift, evidence
cutoff, selector version, rejection reason). No schema change, no rewrite of
existing rows, no change to grading rules or lifecycle stages.

## 5. Production evidence as of 2026-12-03 (read-only measurement)

Ledger: 68 settled rows / 29 snapshots (football 10, basketball 19), all
PRE_MATCH; prediction timestamps 2026-12-01T00:09Z–10:20Z.

| Sport | Market | Selection | n | Accuracy | Base rate | 95% CI | ECE | Grade |
|---|---|---|---|---|---|---|---|---|
| football | match_result | home_win | 7 | 100% | 70% | 64.6–100% | 0.385 | INSUFFICIENT_DATA |
| football | match_result | away_win | 3 | 33.3% | 10% | 6.1–79.2% | 0.384 | INSUFFICIENT_DATA |
| football | double_chance | home_or_draw | 6 | 100% | 90% | 61.0–100% | 0.151 | INSUFFICIENT_DATA |
| football | double_chance | home_or_away | 3 | 66.7% | 80% | 20.8–93.9% | 0.217 | INSUFFICIENT_DATA |
| football | double_chance | away_or_draw | 1 | 100% | 30% | 20.7–100% | 0.303 | INSUFFICIENT_DATA |
| football | btts | yes | 6 | 50% | 60% | 18.8–81.2% | 0.169 | INSUFFICIENT_DATA |
| football | btts | no | 4 | 25% | 40% | 4.6–69.9% | 0.328 | INSUFFICIENT_DATA |
| basketball | moneyline | home_win | 14 | 50% | 52.6% | 26.8–73.2% | 0.251 | INSUFFICIENT_DATA |
| basketball | moneyline | away_win | 5 | 40% | 47.4% | 11.8–76.9% | 0.235 | INSUFFICIENT_DATA |
| basketball | total_points | over (224.5) | 18 | 44.4% | 42.1% | 24.6–66.3% | 0.171 | INSUFFICIENT_DATA |
| basketball | total_points | under (224.5) | 1 | 100% | 57.9% | 20.7–100% | 0.303 | INSUFFICIENT_DATA |

`over_under` and `team_goals` have zero settled rows: their grading wiring is
new, so they become eligible only as future fixtures grade through the normal
lifecycle.

### Chronological out-of-sample evaluation

Strict mode (evidence predicted **and settled** before each decision; 5-sample
floor used to make the test non-vacuous): 29 fixtures, selector recommended
**0**, so no selector accuracy is reported. Primary-market approach on the same
fixtures: 17/29 correct (58.62%).

Relaxed prediction-time-only sensitivity check (labelled non-authoritative):
same 29 fixtures, selector recommended **0**.

The correct conclusion is that the current evidence base cannot support a
recommendation. The selector abstains rather than promoting a market.

### 5.1 Evidence gap, 2026-12-12

`market_intelligence.report()` now also returns a `data_integrity` block so a
gap report is measured, not assumed:

| Field | Meaning |
|---|---|
| `ledger_rows` | Every row in `prediction_grading_ledger`. |
| `ledger_rows_without_snapshot` | Rows whose `snapshot_id` has no snapshot. |
| `settled_rows_loaded` | WON/LOST rows the evidence query could use. |
| `settled_rows_without_usable_outcome` | Loaded rows with no usable goals, so no market can be settles from them. |
| `duplicate_settled_rows_collapsed` | Repeated snapshots of the same fixture and context. |

The ledger has **no foreign key** to `prediction_snapshots`; the evidence query
is an inner join, so an orphaned row can never inflate a sample. The counter
exists to show whether orphans exist instead of assuming none do.

What was actually run on 2026-12-12: the read-only report against a freshly
initialised, empty SQLite store (schema from `storage.init_db()` and
`lifecycle_storage.ensure_schema()`). Result: 0 settled rows, 0 ledger rows,
0 orphans, and every graded market `INSUFFICIENT_DATA` with 0 segments. This
proves the audit path and its honest empty answer; it is **not** a measurement
of production evidence.

Production numbers stay as reported in §5 (68 settled rows on 2026-12-03) until
the report is run with `NEON_DATABASE_URL`. That variable is not available in
this workspace, so no current production gap table can be produced here. The
gap is a credential/approval blocker, not a code gap.

Sufficient evidence today: **none**. `MIN_SAMPLES = 30` is not met by any
selection in the last measured snapshot, so the global ranking correctly
returns `NO_QUALIFYING_SELECTION`. Additional public history does not fix this:
only the bot's own settled predictions lower the gap, so acquisition of
historical *fixture* data is not a substitute for graded prediction evidence.

## 6. Telegram

Default reply:

```
Fixture: Team A vs Team B
Best Market: 1X2 — Match Result
Selection: Team A Win
Probability: 62%
Confidence: MODERATE
Historical: 65.0% (n=40, 95% CI 50%–78%)
```

When nothing qualifies:

```
Fixture: Team A vs Team B
Best Market: NO STRONG MARKET
Selection: —
Probability: —
Confidence: INSUFFICIENT_DATA
Reason: insufficient_evidence
```

The detailed contract reply keeps the legacy probability-margin confidence line
and adds the evidence-based block (market, selection, probability, historical
confidence, accuracy, CI, base rate, lift, calibration error, scope, cutoff,
selector version, value status).

Every multi-fixture reply ends with a cross-fixture ranking block:

```
🏆 Strongest qualifying selections across 12 fixtures:
1. Team A vs Team B — 1X2 — Match Result: Team A Win (HIGH evidence, 65.0% on 40, lift lower bound +9.6%)
2. Team C vs Team D — Both Teams to Score: Yes (MODERATE evidence, 58.0% on 55, lift lower bound +3.4%)
Ranked 2 of 2 qualifying selections from 12 evaluated fixture decisions.
```

When nothing qualifies, the same block states that none of the evaluated
fixtures cleared the gate and lists the rejection reasons. The totals block also
reports the ranking population, ranked/returned counts, duplicate records
removed and any truncation, so a shortened list is never silent.

## 7. Reproduction

```
python market_intelligence.py --min-samples 30 --evaluation-min-samples 5 \
    --out market_intelligence_report.json
```

The report is read-only: it never writes to the database.
