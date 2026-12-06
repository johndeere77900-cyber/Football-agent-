# Command Center — Production Integration, 2026-12-06

Scope: make the existing Telegram Command Center the real user-facing interface to the
production Football Agent, and prove it on the production Neon database.

PR: https://github.com/johndeere77900-cyber/Football-agent-/pull/64 (branch
`feat/phase2-integration-validation`, **not merged**).

---

## 1. Starting state (verified, not remembered)

| Item | Value |
| --- | --- |
| `origin/main` | `858bf04b2c36900933cb9ba11f2fe7d4a58aab0c` |
| Starting PR head | `dd98009f0e57c086f215ee5e0233b07cfabb30b6` |
| PR #64 state | `open`, `merged: false`, `mergeable_state: clean`, not draft (checked via GitHub REST at the start of this task) |
| Branch ahead of main | 4 commits, 3 files (`config.py`, two evidence reports) |

The repository was refreshed with a real fetch before anything was measured; no local
reference was trusted.

## 2. The actual execution path (traced)

```
USER
 → Command Center Telegram bot (transport owned by the Val Town webhook)
 → .github/workflows/telegram_webhook.yml (workflow_dispatch, one message per run)
 → python3 telegram_bot.py
 → telegram_bot.process_telegram_update()      <- router, authorization, idempotency, request state
 → telegram_bot.handle_*_op()                  <- operation handlers
 → live_lifecycle.discover / prematch / list_tracked / grade / verify_results
 → prediction_engine + market_intelligence      <- production model and selector
 → storage (Neon)                               <- immutable snapshots, ledger, history
 → telegram_bot.send_message()                  <- the reply
```

The bot never owns a second prediction engine: every prediction body is read from a
persisted `prediction_snapshots` row produced by the same lifecycle stage the schedulers
run (`live_lifecycle.prematch`). Confirmed in `_lifecycle_predictions`, which now carries
the stored model version, cutoff, quality gate and selector result through to the reply.

## 3. Defects found and fixed

| # | Defect | User-visible symptom | Fix |
| --- | --- | --- | --- |
| 1 | The selector result is persisted inside a snapshot's `confidence` payload, but `_lifecycle_predictions` never lifted it onto the prediction object | Every snapshot, selected or not, rendered as `Best Market: NO STRONG MARKET / Probability: —` (the Dallas–San Antonio screenshot) | Lift `market_selection` from the snapshot (top level, then `confidence`) and enforce the selected-market contract |
| 2 | The concise reply only ever printed the *selected* market's probability | "No strong market" hid the model's real probabilities entirely | New `Calculated probabilities:` block prints every calculated distribution (1X2, double chance, BTTS, goals, team goals, moneyline, totals) whether or not a market was selected |
| 3 | The two cases were conflated | "No strong market" looked identical to "no prediction" | Reply now distinguishes: selected market / prediction available but no market passed the threshold (with reason) / genuinely unavailable (with the actual reason) |
| 4 | Named-fixture requests ignored the team names | `predict Tottenham vs Fulham` returned Heerenveen vs SC Cambuur — an unrelated fixture | `_named_fixture_from` + `_row_matches_teams`; a named request is answered for that fixture or says honestly that it is not tracked, listing the real fixtures that are |
| 5 | Fixture listing only read lifecycle rows and never discovered | "list today football games" could answer with nothing while a provider had fixtures | `_discover_for_listing` runs the real discovery stage, then re-reads persisted lifecycle rows; discovery counts are reported |
| 6 | A message naming both sports was answered for one | "prediction today football and basketball" returned only the first sport | `handle_predict_op` answers every named sport unless a single competition was requested |
| 7 | Basketball/total-points and line markets were formatted as percentages | `Line 22450%`, `Away Over 0 5 69%` | Only values in `[0,1]` are probabilities; lines print as `line 224.5 —`, keys print as `Over 0.5` / `Away Over 1.5` |
| 8 | `final results` / `grading` routed to the live handler, which only read lifecycle stages | "No verified result has been graded yet" while the ledger held 117 graded rows | New `results` operation reads `prediction_grading_ledger` directly (totals + most recent settled predictions + settled accuracy) |
| 9 | `/accuracy` read the legacy `predictions` table | Reported `Graded: 0 / 0.0%` while 17 football and 25 basketball predictions were settled | `handle_accuracy_op` now uses `prediction_performance.settled_prediction_report()` (WON/LOST only, one snapshot per fixture and context) |
| 10 | `/test` returned canned numbers ("470 tests", "ZERO real API calls") | Fabricated status | Now reports live facts (database, model path, graded counts) and states that test results belong to CI |
| 11 | Tracked fixtures with no snapshot were skipped silently | A tracked-but-unpredicted fixture vanished | Counted and reported as `Tracked Without A PRE_MATCH Snapshot` in the diagnostics |
| 12 | Two provider names resolved to nothing | Ajax Amsterdam (Eredivisie) and Académico de Viseu (Primeira Liga) fixtures were dropped during discovery | Competition-scoped aliases added in `config.FOOTBALL_CANONICAL_TEAM_ALIASES` (same mechanism as the Hull City / Nacional fix) |

## 4. Changed files

| File | Change |
| --- | --- |
| `telegram_bot.py` | Selector/version/context wiring, probability rendering, named-fixture filter, discovery-on-listing, multi-sport prediction, `results` operation, ledger-backed accuracy, honest `/test`, line/probability formatting |
| `prediction_performance.py` | Public `settled_rows()` and `settlement_totals()` accessors for the ledger (no behaviour change to the report) |
| `config.py` | `("ajax amsterdam", 88): "ajax"`, `("academico de viseu", 94): "academico_viseu"` |
| `tests/test_telegram_bot.py` | Updated the three pinned concise-reply tests to the required behaviour and added a no-strong-market-carries-probabilities test |

No production rows were updated, deleted, truncated, rebuilt or bulk-regraded.

## 5. Production verification (production Neon, real code path)

Entry point used: `telegram_bot.process_telegram_update()` — the exact function
`.github/workflows/telegram_webhook.yml` calls. **The transport is the only part not
exercised** (no bot token in this environment, see §9).

### 5.1 Fixture discovery and listing

`list today football games` (2026-12-06):

```
📅 Football Fixtures for today (2026-12-06):
• Heerenveen vs SC Cambuur — 12:15 WAT (Eredivisie)
• Genoa vs Torino — 12:30 WAT (Serie A)
• Osasuna vs Elche — 14:00 WAT (La Liga)
• Ajax Amsterdam vs FC Utrecht — 14:30 WAT (Eredivisie)
• Go Ahead Eagles vs FC Twente — 14:30 WAT (Eredivisie)
• Everton vs Fulham — 15:00 WAT (Premier League)
• Newcastle United vs Sunderland — 15:00 WAT (Premier League)
• Troyes vs Lyon — 15:00 WAT (Ligue 1)
• Lazio vs Atalanta — 15:00 WAT (Serie A)
• Schalke 04 vs Borussia Dortmund — 15:30 WAT (Bundesliga)
```

`list today basketball games` returned the four NBA games of the local day
(Detroit–Boston, Portland–Memphis, Houston–Phoenix, Utah–Milwaukee). A single request
naming both sports returns both lists in one reply.

Discovery refreshed with the new aliases:

```json
{"stage": "discover", "discovered": 24, "tracked": 2, "unresolved": 0,
 "identity_failures": 0, "provider_conflicts": 0, "stage_failures": [],
 "provider_attempts": [{"provider": "espn_soccer", "outcome": "success", "count": 24}]}
```

### 5.2 Prediction — probabilities without a strong market

`predict Premier League today` → Everton vs Fulham (the first tracked EPL fixture):

```
Fixture: Everton vs Fulham
Competition: Premier League · PRE_MATCH
Kickoff: 2026-12-06 15:00 WAT
Best Market: NO STRONG MARKET
Selection: —
Probability: —
Confidence: NO STRONG MARKET
Reason: prediction available, but no market passed the selection threshold

Calculated probabilities:
• 1X2 — Match Result: Home win 47%, Draw 31%, Away win 22%
• Double Chance: Home or draw 78%, Home or away 69%, Away Or Draw 53%
• Both Teams to Score: Yes 41%, No 59%
• Total Goals Over/Under: Over 1.5 63%, Over 2.5 34%, Over 3.5 15%, ...
• Team Goals Over/Under: Away Over 0.5 54%, ... Home Over 0.5 73%, ...
Model: model v3.0.0 · features v3.0.0 · quality gate PASS
Data cutoff: 2026-12-01T10:24:25Z
Snapshot: #78
```

This is exactly the reported regression corrected: a valid prediction with no qualifying
market now returns its calculated probabilities, model version, quality gate and snapshot
reference instead of a row of dashes.

`predict NBA today` and `predict La Liga today` returned the same shape for
Detroit–Boston and Osasuna–Elche.

### 5.3 Named fixture

- `predict Everton vs Fulham` → that fixture, snapshot #78 (the stored one).
- `predict Tottenham vs Fulham` → `No stored football prediction for Tottenham vs Fulham on today (2026-12-06)` plus the real tracked list. No unrelated fixture is substituted and no probability is invented.

### 5.4 LIVE

`live` at 08:40Z: no fixture tracked in play (all football kickoffs are later in the day),
reported honestly; the grading ledger total is shown instead of a false "nothing graded".
No LIVE snapshot exists yet, and none was synthesised.

### 5.5 Results, grading, performance

`final results` now reads the ledger:

```
🏁 RESULTS & SETTLEMENT
• Ledger rows: 46 LOST, 71 WON
Most recent settled predictions:
• 2026-12-05 basketball fixture 401909450 · total_points · under at 100% · WON · LIVE
• 2026-12-05 basketball fixture 401909450 · moneyline · home_win at 95% · WON · LIVE
• 2026-12-05 basketball fixture 401909450 · moneyline · away_win at 52% · LOST · LIVE
...
Settled accuracy:
Football: Graded: 17 (11W/6L) · accuracy 64.7% (95% CI 41%–83%)
  – PRE_MATCH: 17 settled at 64.7% (insufficient_sample)
Basketball: Graded: 25 (14W/11L) · accuracy 56.0% (95% CI 37%–73%)
  – PRE_MATCH: 24 settled at 54.2% (insufficient_sample)
  – LIVE: 1 settled at 100.0% (insufficient_sample)
```

`performance` returns the same honest summary. `insufficient_sample` is reported because
the 30-settled-example floor is intact; no floor was lowered.

### 5.6 Model status

`model status`: football and basketball v3.0.0, features v3.0.0, calibration v3.0.0,
calibration status `UNAVAILABLE`, quality gate `ACTIVE`. No model or calibrator was
promoted; `promoted_at` remains NULL for all candidate artifacts.

## 6. Idempotency

A full 14-command journey batch was run against production; every table count was
identical before and after:

| Table | Before | After |
| --- | --- | --- |
| `prediction_snapshots` | 228 | 228 |
| `live_match_lifecycle` | 300 | 300 |
| `prediction_grading_ledger` | 117 | 117 |
| `historical_basketball_games` | 9608 | 9608 |
| `model_artifacts` | 8 | 8 |

Repeating `predict Premier League today` returned snapshot #78 both times.

## 7. Additive production writes from this task

Discovery with the corrected identities persisted two previously dropped fixtures as
normal PRE_MATCH snapshots (v3.0.0, quality gate PASS):

| Snapshot | Fixture | Idempotency key |
| --- | --- | --- |
| 229 | 401875528 Ajax Amsterdam vs FC Utrecht (Eredivisie) | `football:401875528:PRE_MATCH:2026-12-06T13:30Z` |
| 230 | 401885380 FC Famalicão vs Académico de Viseu (Primeira Liga) | `football:401885380:PRE_MATCH:2026-12-06T20:30Z` |

Counts: `prediction_snapshots` 228 → 230 (football PRE_MATCH 151 → 153).
`live_match_lifecycle` 300, `prediction_grading_ledger` 117,
`historical_basketball_games` 9608, `model_artifacts` 8 — unchanged.
Nothing was deleted or overwritten.

## 8. Tests

```
python -m pytest tests -n 4 --dist loadfile -p no:seleniumbase --timeout=240
1038 passed, 8 skipped in 130.06s
```

The focused Command Center set (`test_telegram_bot.py`, `test_market_intelligence.py`,
`test_live_pipeline_lifecycle.py`) is 112 of those. CI's result for the final commit is
reported in the hand-off; a first CI attempt on `9165986` failed one test that pinned the
old canned `/test` and `/accuracy` text, which was corrected along with the handlers.

## 9. Blocked and not claimed

| Capability | Status | Evidence / owner action |
| --- | --- | --- |
| Telegram message delivery | **CREDENTIAL BLOCKED** | Neither `TELEGRAM_BOT_TOKEN` nor `TELEGRAM_CHAT_ID` exists in this environment. The worker builds the reply and calls `send_message`; delivery itself is unverified. Owner must keep both secrets configured in the repository (they are already referenced by `telegram_webhook.yml`). |
| The acknowledgement message | **NOT IN THIS REPOSITORY** | "I'm on it — I'll process that request…" is emitted by the external Val Town webhook before dispatch. It cannot be edited here; what can be guaranteed (and is) is that the worker always follows it with a real result or a specific error. |
| Autonomous schedules | **OWNER BLOCKED** | `GET https://api.github.com/repos/johndeere77900-cyber/Football-agent-/actions/variables/AUTONOMOUS_SCHEDULES_ENABLED` → **401 Requires authentication**; no `gh`, no `GITHUB_TOKEN`/`GH_TOKEN` in this environment. Owner action: set repository variable `AUTONOMOUS_SCHEDULES_ENABLED=true` (Settings → Secrets and variables → Actions → Variables). Without it every cron in `autonomous.yml` exits at its gate. |
| LIVE production prediction | **PENDING FIXTURE** | No tracked fixture was in play during testing; the LIVE code path is covered by tests, but no LIVE snapshot has been produced in production today. |
| Admin actions (retrain, config, provider policy) | **NOT EXPOSED** | `retrain` returns an explicit "not currently available"; there is no destructive command in the bot. |

## 10. Capability matrix

| Capability | Classification |
| --- | --- |
| Fixture discovery + identity resolution through the bot | PRODUCTION VERIFIED (0 unresolved on refreshed discovery) |
| Today's football / basketball listings | PRODUCTION VERIFIED |
| PRE_MATCH prediction through the production model | PRODUCTION VERIFIED (snapshots #78, #72, #74, #76, #229, #230) |
| Probabilities returned when no market qualifies | PRODUCTION VERIFIED |
| Named-fixture prediction / honest refusal | PRODUCTION VERIFIED |
| Idempotent repeated requests | PRODUCTION VERIFIED (identical counts, same snapshot ids) |
| Results / grading visibility | PRODUCTION VERIFIED (ledger totals and settled list) |
| Performance and settled accuracy | PRODUCTION VERIFIED (17 football / 25 basketball settled) |
| Model status and version provenance | PRODUCTION VERIFIED |
| Provider status / health | PRODUCTION VERIFIED |
| LIVE prediction in production | IMPLEMENTED AND TESTED, NOT PRODUCTION VERIFIED (no fixture in play) |
| Telegram delivery | CREDENTIAL BLOCKED |
| Autonomous schedules | OWNER BLOCKED (401) |
| Model/calibration promotion | UNCHANGED — no candidate promoted |

## 11. Safety

- No `DELETE`, `TRUNCATE`, `DROP`, rebuild or bulk regrade was run.
- No model was promoted; the 30-sample floor is untouched.
- No provider was retired or re-enabled.
- No secret value appears in this report, the code or the commit.
- The bot exposes no command that can delete history, rebuild tables or change provider
  policy; administrative actions return explicit refusals.
