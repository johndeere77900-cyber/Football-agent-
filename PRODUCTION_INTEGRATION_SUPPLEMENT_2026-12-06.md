# Production integration supplement — Telegram wiring, data integrity, prediction, learning, autonomy

Date: 2026-12-06
Branch: `feat/phase2-integration-validation` (PR #64, unmerged)
Repository: `johndeere77900-cyber/Football-agent-`

This document is the handoff for the master supplement. Every number below was
measured against the production Neon database (`dark-hall-82163232`,
`br-long-mountain-b5zwly7k`, `neondb`) or against the repository at the commit
listed at the end. Where something could not be verified, it says so in the
same sentence; nothing is reported complete because its code exists.

Status legend:

* **VERIFIED (prod)** — observed in the production database or a production run
  during this session.
* **VERIFIED (local)** — exercised locally against the real code path; not a
  production run.
* **CODE-VERIFIED** — traced through callers and tests, no production run.
* **BLOCKED** — cannot be done from this environment; reason and the exact
  owner action are given.

---

## 1. Repository state

| Item | Value |
| --- | --- |
| Repository | `johndeere77900-cyber/Football-agent-` |
| Branch | `feat/phase2-integration-validation` |
| Starting HEAD (this session) | `028acd9b875195dc396c390bdcde8c0b4ae2d5fe` |
| `origin/main` at refresh | `858bf04b2c36900933cb9ba11f2fe7d4a58aab0c` |
| Remote branch ref at refresh (local tracking ref) | `dd98009f0e57c086f215ee5e0233b07cfabb30b6` (stale, see below) |
| Divergence vs main | 9 commits ahead, 0 behind |
| Working tree at start | clean |

The local remote-tracking ref read `dd98009` while local `HEAD` was `028acd9`.
That tracking ref was stale: the push at the end of this session reported
`028acd9..fe8deee  HEAD -> feat/phase2-integration-validation`, a plain
fast-forward, which proves the real remote head was `028acd9` and that the three
previous commits (`13ac87b`, `fb92c19`, `028acd9`) were already published. The
tracking ref was refreshed after the fact; the stale value is recorded here so
the earlier reading is not mistaken for a divergence. No history was rewritten
and nothing was force-pushed.

Commits added this session: `265df79` (Telegram wiring for every runtime, the
`--notify-event` primitive, delivery-provenance fix and its tests) and
`d222181` (this report), followed by one correction commit that fixed this
section after the stale-tracking-ref reading. Final branch HEAD: `fe8deee` or
its successor; the push receipt records the exact range.

## 2. Pull request

* URL: https://github.com/johndeere77900-cyber/Football-agent-/pull/64
* State at start: open, unmerged, head = the branch above.
* No duplicate PR was created; no merge and no push to `main` was performed.

## 3. CI

CI is triggered by the push to the PR branch (`test.yml`: `test` and `postgres`
jobs). This environment has **no GitHub token and no `gh` CLI** (`gh auth
status` unavailable, no `GH_TOKEN`/`GITHUB_TOKEN` in the environment), so the
run for the final HEAD could not be read back here. The previous HEAD
(`028acd9`) was reported green on run `47645239927`; that result does not cover
the commits added after it.

* **BLOCKED (read-back only):** exact final-HEAD run id/result must be read from
  the PR page or with an authenticated token.
* Local verification of this session's change is in section 24.

## 4. Telegram credentials — where they live

The credentials are **not missing**; they are GitHub Actions repository secrets
that this agent environment cannot read. References in tracked workflow files:

| Location | Reference |
| --- | --- |
| `.github/workflows/telegram_webhook.yml` (lines 83–84, 151–152, 167–168) | `secrets.TELEGRAM_BOT_TOKEN \|\| secrets.TELEGRAM_TOKEN`, `secrets.TELEGRAM_CHAT_ID` |
| `telegram_bot.py` (lines 40–45) | reads `TELEGRAM_BOT_TOKEN` or `TELEGRAM_TOKEN`, and `TELEGRAM_CHAT_ID` |
| `operational_notifications.py` | `default_chat_id()` and `_telegram_configured()` delegate to `telegram_bot` |

Before this session only the webhook workflow passed those secrets. The
autonomous, daily, historical and backtest workflows received only
`NEON_DATABASE_URL`, so every notification produced by a scheduled or manual run
degraded to `notification_held` with `telegram_configured: false`. **That was a
wiring defect, not a missing credential, and it is now fixed** (section 7).

The Val Town webhook that owns inbound transport is outside this repository's
tracked configuration; its outbound delivery uses the same two secrets above.

## 5. Actual Telegram delivery and receipt

**Not verified. No message was sent to or received by the Command Center.**

Evidence:

* This environment has `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TOKEN` and
  `TELEGRAM_CHAT_ID` unset; only GitHub Actions runs (and the Val Town webhook)
  hold the values.
* Production `--notification-status` reports `telegram_configured: false` and
  every operational notification from the real runs is `held` with
  `last_error: no_chat_id_configured`.
* Five `notification_delivered` rows exist in production, all with
  `telegram_message_id = 900001` and all written within six seconds on
  2026-12-06T11:11. They came from the controlled in-process transport test, not
  from Telegram. Their stored `transport` field said `telegram`, which
  misrepresented a stub as a receipt.

That last point was a real provenance defect and is fixed: `dispatch()` now
records `transport: injected_test` and `verified_receipt: false` whenever a
caller injects a transport, and only the default transport writes
`transport: telegram` / `verified_receipt: true`. Older rows keep their original
values; they are history and were not rewritten.

No credential value appears in this report, the repository, or any log.

## 6. Outbox: deduplication, retry, recovery

**VERIFIED (prod, with controlled transport) and VERIFIED (local, real
dispatcher).**

Production fold over `lifecycle_events` (33 notification events, 12 logical
notifications): `delivered 5`, `held 5`, `abandoned 2`. The two `abandoned`
rows are legacy history from before held-notification semantics existed and were
left untouched.

* Deduplication: `notify_operation` keys on `{dedupe_key}:{status}`, so a start
  and its completion are distinct, and a retried report of the same event is
  ignored. Re-running `--notify-event` with the same `--notify-correlation`
  produced no new `notification_queued` row (2 rows total for two calls,
  verified locally against a fresh database).
* Retry: a failed transport records `notification_retry_scheduled` with
  `attempt` and `next_attempt_at` computed by `BASE_BACKOFF_SECONDS * 2^(n-1)`,
  capped at `MAX_ATTEMPTS = 5`.
* Recovery: after a failure, the next successful dispatch wrote
  `notification_delivered` with `attempt: 2` and a message id, and the folded
  state became `delivered` with `attempt_log: ["failed", "delivered"]`.
* Held, not lost: without a chat id the notification is `notification_held`
  with `owner_action: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID`; it stays
  deliverable.
* Isolation: notification failures never raise into the calling stage; the
  prediction/grading/learning result is unaffected (covered by tests).

## 7. Notification coverage of autonomous work

Wired in code, and now wired in the workflows that run it.

| Operation | Start | Completion | Failure |
| --- | --- | --- | --- |
| `autonomous:discover` | ✔ | ✔ | ✔ |
| `autonomous:prematch` | ✔ | ✔ | ✔ |
| `autonomous:live` | ✔ | ✔ | ✔ |
| `autonomous:verify-results` | ✔ | ✔ | ✔ |
| `autonomous:grade` | ✔ | ✔ | ✔ |
| `autonomous:learn` | ✔ | ✔ | ✔ |
| `workflow:daily_predictions` | ✔ (new) | ✔ (new) | ✔ (new) |
| `workflow:historical_acquisition` | ✔ (new) | ✔ (new) | ✔ (new) |
| `workflow:backtest` | ✔ (new) | ✔ (new) | ✔ (new) |

New this session:

* Every `main.py` step in `autonomous.yml`, `daily.yml`, `historical.yml` and
  `backtest.yml` now receives `TELEGRAM_BOT_TOKEN`/`TELEGRAM_TOKEN` and
  `TELEGRAM_CHAT_ID`.
* A reusable manifest event primitive: `main.py --notify-event OPERATION
  --notify-status {started,success,partial,failed,recovered}
  --notify-correlation ID --notify-summary TEXT`. It publishes through the same
  outbox, dispatches immediately, and prints the delivery outcome including
  `telegram_configured`.
* `autonomous.yml` reports a job failure that happened *before* the stage could
  report (dependency install, checkout, crash).
* Daily, historical and backtest workflows announce start and report their own
  final `job.status`, so a failure is never silent.
* `tests/test_workflow_notification_wiring.py` (9 tests) pins this: any step
  invoking `main.py` must carry both secret references, each operational
  workflow must report its own outcome, and the schedules must stay gated on
  `vars.AUTONOMOUS_SCHEDULES_ENABLED == 'true'`.

Ownership/cleanup: `events`, `notifications`, `jobs` handlers in
`telegram_bot.py` read the same fold, so the Command Center can list current
jobs, recent events, failures, undelivered notifications, provider health,
database health and scheduler health.

Delivery of these events is still **BLOCKED** on the same credential/read-back
gap as section 5: the wiring is correct, the transport has never been exercised
from an Actions run in this session.

## 8. Scheduled autonomous execution

**BLOCKED — permission.** `AUTONOMOUS_SCHEDULES_ENABLED` is a repository
variable; reading it via the GitHub API returned HTTP 401 in the previous
session and this session has no token at all. No scheduled run was triggered
from here, so autonomous operation is **not** claimed active.

Owner action, exactly: Repository → Settings → Secrets and variables → Actions →
Variables → set `AUTONOMOUS_SCHEDULES_ENABLED` to `true` (and confirm
`NEON_DATABASE_URL`, `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` exist as secrets).
After that, one manual `workflow_dispatch` of `autonomous.yml` (stage `cycle`)
proves the schedule path end to end, including the Telegram event.

## 9. Team identity and alias coverage (production, measured now)

Table `team_aliases` present in Postgres, 5,972 rows; `team_identities` 5,813
rows remains the authority.

Football, 1,226 observed names:

| League | Known | Canonical | Coverage | Unresolved |
| --- | --- | --- | --- | --- |
| 39 Premier League | 31 | 31 | 100.0% | 0 |
| 140 La Liga | 38 | 36 | 94.7% | 0 |
| 135 Serie A | 40 | 39 | 97.5% | 0 |
| 78 Bundesliga | 55 | 50 | 90.9% | 0 |
| 61 Ligue 1 | 40 | 36 | 90.0% | 0 |
| 2 Champions League | 305 | 131 | 43.0% | 150 |
| 3 Europa League | 464 | 442 | 95.3% | 11 |
| 5 Nations League | 73 | 60 | 82.2% | 0 |
| 1 World Cup | 41 | 41 | 100.0% | 18 |
| 4 Euro | 67 | 55 | 82.1% | 0 |
| 88 Eredivisie | 37 | 37 | 100.0% | 0 |
| 94 Primeira Liga | 35 | 35 | 100.0% | 0 |

Totals: `known=1226 canonical=993 verified=993 coverage=81.0%`,
`unresolved=179`, `ambiguous=0`, `duplicate_identity_groups=188`,
`cross_competition_ids=83`, `conflicting_mappings=31`.
Basketball: 59/59 = 100%.

The 179 unresolved names are not silent: each is recorded with sport,
competition, provider, provider team id and reason, and is reported by
`--team-identity-coverage` and through the Command Center. 150 of them are
Champions League entrants whose only observation is a qualifying-round name that
no provider id corroborates yet; resolving those without evidence would mean
inventing canonical teams, which was explicitly not done.

Resolver probes (all correct, no cross-club merge):
`'Ajax Amsterdam' → football_team_ajax`, `'Hull City' → football_team_hull`,
`'Athletic Bilbao' → football_team_athletic_bilbao`,
`'PSG' → football_team_paris_saint_germain`,
`'Spurs' → football_team_tottenham`, `'Wolves' → football_team_39_wolverhampton`,
`'Inter' → football_team_inter_milan`, `'Sporting CP' → football_team_sporting_cp`.

## 10. Remaining unresolved identities and conflicts

* 179 unresolved football names (152 above are explained by competition scope;
  see the per-league table), 0 ambiguous.
* 31 conflicting name+competition mappings: reported, not repaired, because
  each needs provider evidence rather than a guess.
* 562 ESPN scoreboard fixtures still have no canonical id — all of them in
  league 5 (458) and league 1 (104). ESPN scoreboard rows store raw names and
  canonicalise at prediction time; that is safe for reading, but it means those
  fixtures cannot join the historical feature path, which is why they are
  reported rather than hidden.

## 11. Duplicate canonical identity analysis

188 `split_identity_groups` are reported as candidate duplicates. They are not
merged. The metric deliberately excludes women's/youth/reserve suffixed
variants (`_w`, `_u19`, `_ii`, …) because those are different teams; 83
canonical ids legitimately span competitions (a club in both its league and the
Champions League), which is not a duplicate either. Merging on name similarity
alone would collapse different clubs, so nothing was merged.

## 12. Cross-provider duplicate fixtures (production)

Grouped by kickoff date + canonical pair, requiring more than one source:

| Measure | Value |
| --- | --- |
| Groups | 264 |
| Rows involved | 528 |
| Groups with conflicting scores | **0** |
| Groups with agreeing scores | 264 |

Name-based grouping (date + normalised names, any canonical state): 250 groups,
500 rows. Provider pairs: `football_data_org+uefa_match_v5` 91,
`api_football+openfootball_internationals` 59, `api_football+uefa_match_v5` 46,
`openfootball_internationals+uefa_match_v5` 34, `api_football+football_data_csv`
12, `openfootball_json+uefa_match_v5` 8.

Every duplicate group agrees on the final score, so these are redundant
observations, not contradictions. Nothing was deleted or overwritten (the
supplement forbids destructive reconciliation without separate approval). The
read-only reconciliation report is `--report-team-identity-conflicts` plus the
queries above; a merge would need an explicit owner decision.

## 13. Production database coverage

| Item | Value |
| --- | --- |
| Football fixtures | 25,160 |
| Basketball games | 9,610 |
| Football enrichment rows | 48,002 |
| Basketball team-stat rows | 19,152 |
| Basketball player-stat rows | 256,456 |
| Team identities / aliases | 5,813 / 5,972 |
| Prediction snapshots | 230 |
| Grading ledger | 281 |
| Backtest runs | 2 |
| Model artifacts (all candidate) | 10 |
| Calibration versions | 12 (0 promoted) |

Football by source (all rows have final scores): `football_data_csv` 16,630,
`uefa_match_v5` 3,170, `api_football` 2,193, `football_data_org` 1,233, `mixed`
927, `espn_scoreboard` 562, `openfootball_internationals` 277,
`openfootball_json` 119, `espn_soccer` 49.

Status mix: FT 25,021 · Scheduled 52 · PEN 44 · AET 37 · FT-Pens 6.
Missing canonical ids: 562 / 25,160 (2.2%).
Datasets: football 96 COMPLETE, basketball 7 COMPLETE + 1 INCOMPLETE.

No football lineup or player-statistics table exists. Basketball does have both
(19,152 team / 256,456 player rows), so the asymmetry is real and is not
presented as parity.

## 14. Enrichment: what is missing and why

| Source | Rows | xG | Possession | Shots | Corners | Cards |
| --- | --- | --- | --- | --- | --- | --- |
| fotmob | 24,261 | 20,053 | 24,261 | 24,261 | 24,261 | 23,315 |
| football_data_csv | 11,907 | 0 | 0 | 11,907 | 11,907 | 11,907 |
| reconciled | 6,722 | 0 | 75 | 6,722 | 6,722 | 6,722 |
| espn_soccer_summary | 5,112 | 0 | 5,112 | 5,112 | 5,112 | 5,112 |

Classification of the missing xG/possession:

* **Provider never supplied it**: `football_data_csv` has no xG column at all
  (0 of 11,907), and the ESPN summary endpoint supplies no xG (0 of 5,112).
  These are provider limits, not failed acquisitions.
* **Provider supplied it but is now inaccessible**: all 20,053 xG values come
  from FotMob, whose endpoints return HTTP 401 (provider_health state
  `authentication_failure`, `last_failure_category: http_401`). Existing rows
  are preserved and readable; no new xG can be acquired until access is
  restored. Nothing was back-filled with zero.
* **Identity unresolved**: the 562 ESPN-scoreboard fixtures have no canonical id,
  so they cannot be joined to enrichment keyed by fixture identity.
* **Genuinely unavailable**: no other authorized source in the repository
  (FBref/SoccerData, OpenFootball, OpenLigaDB, Football-Data.co.uk CSV,
  Understat/StatsBomb adapters as present) carries xG for these fixtures —
  checked by source, and no fallback fabricates a value.

Possession is the better-covered field: FotMob 24,261 + ESPN 5,112 + 75
reconciled. It is missing exactly where the provider does not publish it.

## 15. Elo and lineup/player features

* `elo_ratings` contains 0 rows, and it is **not** the production source.
  `main.py` reconstructs ratings chronologically from the historical fixture
  table (`historical_elo.fixture_elo_snapshot(db_fixtures, …, cutoff, …)`) using
  only matches before the cutoff, converts them with
  `elo.win_draw_loss_probabilities`, and blends them at
  `config.ELO_BLEND_WEIGHT = 0.15`.
* When a promoted trained artifact covers both clubs, the Elo blend is
  deliberately disabled (`model_elo_probabilities = None`,
  `model_elo_weight = 0.0`) because the artifact was fitted without it. So Elo
  absence does not affect artifact-driven predictions, and the legacy table has
  no effect on any prediction.
* The model does not require Elo as an input; the feature is optional. Its
  material effect is limited to the 15% blend on the fallback path.
* Football has no lineup/player-statistics tables; the model does not assume
  them (features are form, H2H, league averages, Elo). Basketball lineups and
  player statistics exist and are used by the basketball feature path.

## 16. Provider capability and fallback matrix

From `provider_registry.PROVIDERS` (code) plus `provider_health` (production):

| Provider | Historical | Discovery | Pre-match | Live | Final result | Production state |
| --- | --- | --- | --- | --- | --- | --- |
| `espn_soccer` | — | verified | verified | verified | verified | healthy |
| `espn_nba` | — | verified | verified | partial | verified | healthy |
| `football_data_csv` | historical-only | — | — | — | — | used for historical acquisition |
| `fbref_soccerdata` | historical-only | — | — | — | — | available, not routable live |
| `openfootball` | historical-only | — | — | — | — | available |
| `openligadb` | historical-only | — | — | — | — | available |
| `fotmob` | unavailable | unavailable | unavailable | unavailable | unavailable | `authentication_failure` (HTTP 401) |
| `sofascore` | unavailable | unavailable | unavailable | unavailable | unavailable | not routable |
| `api_basketball` | retired route | — | — | — | — | `isolated`, 6 consecutive failures, *"Free plans do not have access"* |
| `api_football` | retired route | — | — | — | — | healthy; retained for provenance only |

The three providers retired by project policy (API-Football, API-Basketball,
Football-Data.org API) are not used by any operational entry point; their
clients remain so historical provenance stays readable, and the shared retire
gate refuses them in production. No other integration was removed or disabled.

Fallback safety: provider-native ids are never mixed — each observation keeps
its own provider and provider fixture id, merges are recorded as
`provider_observation_merged` (41 events), and conflicting observations stay
unresolved rather than being overwritten.

## 17. Competition-by-competition prediction path

Production `prediction_snapshots` (230 rows) by competition:

| Competition | PRE_MATCH snapshots |
| --- | --- |
| 39 Premier League | 28 |
| 140 La Liga | 23 |
| 135 Serie A | 20 |
| 78 Bundesliga | 18 |
| 61 Ligue 1 | 18 |
| 88 Eredivisie | 16 |
| 94 Primeira Liga | 16 |
| 2 Champions League | 8 |
| 3 Europa League | 6 |
| 12 NBA (basketball) | 75 PRE_MATCH + 2 LIVE |

Competitions 1 (World Cup), 4 (Euro) and 5 (Nations League) have historical data
and are configured, but produced no PRE_MATCH snapshot in the evidence window
because no fixture from them fell inside a discovery window; they are national
team competitions with no club-season calendar in December. They are **not**
claimed as live-verified. The Conference League (id 848) is **not configured and
has no historical data** — it is not supported, and the report does not pretend
otherwise.

Each persisted snapshot carries `model_version`, `feature_version`,
`calibration_version`, `data_cutoff_timestamp`, `quality_gate`,
`reason_codes_json` and the full `model_inputs_json` (features, Elo
probabilities, Elo weight, model source). Abstention is recorded with its
reason, not as an empty answer.

## 18. PRE_MATCH prediction and persistence evidence

* 230 snapshots, 228 `snapshot_persisted` events, 230 `prediction_generated`
  events, 386 `fixture_identity_resolved` events.
* The identity resolver is shared: step 3b of
  `team_identity.resolve_canonical_team_id` consults `team_aliases`, and the
  historical, discovery, merging, PRE_MATCH, LIVE, verification, grading,
  backtesting and training paths all call that resolver. The two special cases
  are safe: ESPN basketball records raw names and canonicalises at prediction
  time (so provenance is preserved), and backtesting reuses persisted canonical
  ids instead of re-resolving against a later alias table (so a backtest cannot
  silently change identity mid-run).
* No fabrication: probabilities are computed from historical features and Elo;
  an insufficient-evidence fixture returns an explicit reason.

## 19. LIVE prediction

* Basketball: 2 LIVE snapshots persisted (`prediction_context = LIVE`), from the
  earlier 76ers–Hawks lifecycle.
* Football: **no LIVE snapshot in this window** — no tracked football fixture
  was in play. This is a test-window limitation, not a defect.
* Code path: `live_lifecycle.live_stage()` polls tracked lifecycles, records
  `live_match_observations`, keeps PRE_MATCH and LIVE contexts separate,
  persists an immutable LIVE snapshot, and handles interrupted/postponed/
  abandoned states before allowing the final-result transition. Repeated
  polling is idempotent by lifecycle id + observation key.
* Waiting condition for real proof: any tracked football fixture whose provider
  status is in-play during a `--autonomous live` run. The next such fixture
  produces the snapshot automatically.

## 20. Results, grading and performance

* Ledger: 281 rows — football 225, basketball 56 — across `match_result`,
  `double_chance`, `btts`, `over_under`, `team_goals`, `moneyline` and
  `total_points`, each with a settlement status.
* The last production verification run reported `considered 182, verified 29,
  graded_rows 29, persisted 29, deferred 153`; the ledger moved 117 → 281 and
  stalled predictions 34 → 0. The same run's grading was re-executed and
  returned `considered 0, graded 0` (idempotent).
* Results are only settled from a verified provider result; conflicting provider
  results stay unresolved. FT/AET/PEN and FT/AOT are handled by the settlement
  rules version stored with each row.
* No historical outcome was regraded or rewritten.

## 21. Historical training corpus and walk-forward results

Training corpus, measured now (verified results, canonical ids present):

| Sport | Eligible rows | With scores | Leagues | Range |
| --- | --- | --- | --- | --- |
| Football | 24,598 | 25,160 | 12 | 2018-09-06 → 2026-12-05 |
| Basketball | 9,610 | 9,610 | 1 | 2019 → 2026 |

The production learning decision (49 football / 26 basketball eligible
*production* observations against 60/100 thresholds) measures graded production
predictions, not this corpus. The corpus is two orders of magnitude larger and
is the right input for walk-forward training.

Persisted walk-forward evidence (`backtest_runs`, chronological rolling window):

| Run | Competition/season | Sample | Graded | Accuracy | Brier | Log loss | ECE |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `football_39_2025_20261203_104354` | 39 / 2025 | 380 | 292 | 0.4486 | 0.6410 | 1.0686 | 0.0239 |
| `football_39_2024_20261007_065458` | 39 / 2024 | 20 | 20 | 0.6000 | 0.5667 | 0.9649 | 0.0471 |

Market-level rows exist for `match_result`, `double_chance`, `btts` and
`over_under_2_5` per run. ECE is low, which is the useful result here; accuracy
on a three-way market sits near the base rate, and the report does not claim
otherwise.

## 22. Candidate versus incumbent

Ten candidate artifacts exist (football and basketball, daily from 2026-12-03 to
2026-12-06), all with status `candidate`. Calibration candidates on 2026-12-06
were **rejected** for both sports (`insufficient_total_samples`, 49 and 26
against 60/100). Incumbent production model remains `v3.0.0`.

## 23. Promotion and calibration gates

* Incumbent: `v3.0.0`, unchanged.
* 30-sample selector floor: unchanged.
* Calibration promotion: 0 promoted; 12 candidate/rejected rows, latest two
  `rejected`.
* No gate was lowered, bypassed or reinterpreted, and no candidate was promoted
  to make this assignment look finished.

## 24. Blockers, classified

| Blocker | Class | Detail / owner action |
| --- | --- | --- |
| Telegram delivery and receipt unproven | configuration/access | Secrets exist only in GitHub Actions. Wiring is now complete for every workflow; proof needs one Actions run. Owner: confirm `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` exist as repository secrets, then dispatch `autonomous.yml`. |
| Schedules inactive | permission restriction | `AUTONOMOUS_SCHEDULES_ENABLED` read returns 401 without a token. Owner: set the repository variable to `true`. |
| CI result for final HEAD unreadable | permission restriction | No `GH_TOKEN`/`gh` here. Owner: read the run on the PR. |
| FotMob inaccessible | provider access restriction | HTTP 401 on all endpoints; existing xG preserved, no fabrication. |
| API-Basketball isolated | provider access restriction | Free plan lacks the endpoint; retired by policy. |
| 150 Champions League names unresolved | data gap | Qualifying-round names with no corroborating provider id. Needs provider evidence, not a guess. |
| 562 ESPN fixtures without canonical id | data gap | Leagues 5 and 1; raw-name storage is deliberate, but they cannot join the historical feature path. |
| No football LIVE snapshot in window | test-window limitation | No tracked fixture in play; rerun `--autonomous live` during a match. |
| No football lineup/player stats | data gap | No authorized provider supplies them; models do not assume them. |
| Conference League (848) unsupported | data gap | Not configured, no historical data; not claimed. |

## 25. Verification performed this session

* Focused: `pytest -q -p no:seleniumbase tests/test_workflow_notification_wiring.py
  tests/test_operational_notifications.py tests/test_team_alias_knowledge.py`
  → 27 passed (after the provenance fix).
* Full suite: `pytest -q -p no:seleniumbase` → **1065 passed, 8 skipped** in
  388s, exit 0.
* All six workflow files parse as YAML.
* `main.py --notify-event` exercised locally against a fresh SQLite database:
  first call queued + held; identical correlation id produced no duplicate
  queued row; the handler printed `telegram_configured: false` and `held: 1`.
* `main.py --notification-status` run against production Neon: database `ok`,
  `dialect: postgres`, scheduler `unknown`, notifications 12 logical (5
  delivered by the controlled test, 5 held, 2 legacy abandoned).
* `main.py --team-identity-coverage` run against production Neon: numbers in
  section 9.
* Direct production SQL for sections 12–21 (read-only).

Not performed: any Telegram send, any scheduler activation, any destructive
database change, any regrade, any promotion, any direct push to `main`.
