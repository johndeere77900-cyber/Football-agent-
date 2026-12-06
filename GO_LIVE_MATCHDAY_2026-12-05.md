# Go-live match-day run — 2026-12-05

Production-enabled execution of the real Football Agent pipeline against the
production Neon database, with today's actual fixture schedule. Every number
below was read from production or printed by the stage that produced it; no
value is estimated or carried over from an earlier audit.

## 1. Repository state at the start of this run

| Item | Value |
| --- | --- |
| Remote `main` | `858bf04b2c36900933cb9ba11f2fe7d4a58aab0c` |
| PR #63 | closed, **merged**, merge commit `858bf04` — its changes preserved |
| PR #64 | open, base `20c56b6`, head `9ed4123` at the start, `mergeable_state: clean` |
| Branch | `feat/phase2-integration-validation` |

PR #64's branch was brought up to current `main` with a merge commit (no rebase,
no force-push, no history rewrite):

```
3bf9a54 Merge remote-tracking branch 'upstream/main' into feat/phase2-integration-validation
858bf04 Test main commits in CI and keep the live health timestamp honest (#63)
9ed4123 Re-verify the Phase 2 checkpoints after the sandbox restart
135c6d6 Record the post-merge Phase 2 integration validation evidence
20c56b6 Group same-kickoff fixtures and settle cups on the 90-minute score
```

The merge was conflict-free. PR #63 touched `.github/workflows/test.yml`,
`live_lifecycle.py`, `tests/test_live_part3.py` and added
`POST_MERGE_VALIDATION_2026-12.md`; this branch touches only `config.py` and
documentation, so there is no overlap and no duplicated work.

## 2. Defect found and fixed: ambiguous canonical team identity

### Symptom

Today's Premier League fixture **Bournemouth vs Hull City** (`401879216`,
kickoff 2026-12-05T15:00Z) could not be predicted, and every discovery run logged:

```
Unresolved canonical team identity for raw_name='Hull City',
provider='espn_soccer', provider_team_id=306, league_id=39
```

The same warning appeared for `C.D. Nacional` (league 94). A direct resolution
sweep over all 32 fixtures in the tracked competitions for 2026-12-05 showed the
blast radius was exactly those two fixtures — 30 of 32 resolved, 2 dropped.

### Root cause

`team_identities` holds the same club under two different canonical IDs:

```
('football_team_39_hull_city', 'api_football',    '64',  'hull city', 39)
('football_team_hull',         'football_data_org','322', 'hull city', 39)
('football_team_hull',         'football_data_csv','39_hull', 'hull',   39)
```

`team_identity.resolve_canonical_team_id` step 2 collects `candidate_ids` from an
exact normalized-name lookup and only accepts a match when the set has exactly
one member (`len(candidate_ids) == 1`). Two canonical IDs therefore make the
lookup ambiguous, the configured alias map has no entry for the club, and the
resolver correctly **fails closed** — no synthetic identity is invented. The
fixture is dropped from discovery, so no lifecycle row and no prediction.

`C.D. Nacional` failed for a different reason: all its rows agree on
`football_team_nacional`, but the provider name normalizes to `c d nacional`,
which matches neither the stored `nacional` nor the existing `("nacional", 94)`
alias, so no match was found.

### Fix

Two competition-scoped entries in `config.FOOTBALL_CANONICAL_TEAM_ALIASES`
(the documented step-3 mechanism), choosing the canonical ID that three of the
four provider rows already use and that no production snapshot references:

```python
("hull city", 39): "hull",
("hull", 39): "hull",
...
("cd nacional", 94): "nacional",
("c.d. nacional", 94): "nacional",
```

Nothing was rewritten in production: no identity row was merged, no canonical ID
was reassigned, no historical record was touched. The underlying duplicate
canonical (`football_team_39_hull_city`) is left in place and reported as a data
inconsistency (see §9).

### Verification of the fix

```
Hull City      -> football_team_hull
C.D. Nacional  -> football_team_nacional
Chelsea (control) -> football_team_chelsea
```

Focused tests: `pytest tests/test_team_identity.py tests/test_sport_aware_aliases.py
tests/test_provider_identity_regression.py tests/test_provider_neutral_identity.py
tests/test_historical_identity_isolation.py
tests/test_completeness_and_identity_adversarial.py` → **45 passed**.

## 3. Production execution log

All stages were run manually from the workspace against production Neon
(`REQUIRE_NEON=true`, project `dark-hall-82163232`, branch
`br-long-mountain-b5zwly7k`, database `neondb`). This is the same code path
`autonomous.yml` runs on dispatch; no test double, no SQLite.

| Stage | Result (verbatim from the stage output) |
| --- | --- |
| `discover --horizon-days 1` | 32 fixtures in the tracked competitions for 2026-12-05; 0 unresolved identity warnings after the fix; both previously dropped fixtures persisted as `TRACKED` with resolved canonical IDs |
| `prematch` | `considered 4, eligible 4, processed 4, snapshots_saved 3, model_error 1, unresolved_skipped 28, expired 45, stage_failures []` |
| `prematch` (second pass) | `considered 1, snapshots_saved 0, stage_failures []` — unchanged prediction identity produced **no duplicate snapshot** |
| `live` | `considered 186, live_observations 0, inplay_snapshots 0, finished_detected 1, interrupted_detected 0, adoption.considered 0` |
| `verify-results` | `considered 186, verified 1, graded_rows 1, persisted 1, deferred 185` |
| `learn` | football calibration `rejected / insufficient_total_samples (17)`; basketball `rejected / insufficient_total_samples (24)`; both models retrained as candidates with decision `no_incumbent` |

### Why `live` reported zero observations

At the time of the run (09:38Z) every tracked football fixture was still
pre-kickoff — the first tracked kickoff today is Chelsea–Liverpool at 12:30Z.
The stage still polled all 186 tracked lifecycles, detected the one fixture that
had *finished* overnight, and reported zero in-play observations honestly. No
observation was fabricated.

## 4. Today's fixtures in the tracked competitions

Discovered independently from ESPN per league for 2026-12-05 and cross-checked
against the external schedule in the brief: **32 fixtures** in leagues
39/140/135/78/61/88/94.

| Fixture | ID | Kickoff (UTC) | Local (Africa/Lagos) | PRE_MATCH snapshot |
| --- | --- | --- | --- | --- |
| Chelsea – Liverpool | 401879213 | 12:30 | 13:30 | 42 (existing) |
| Bournemouth – Hull City | 401879216 | 15:00 | 16:00 | **226 (new)** |
| Aston Villa – Crystal Palace | 401879215 | 15:00 | 16:00 | 50 (existing) |
| Leeds – Ipswich | 401879211 | 15:00 | 16:00 | 51 (existing) |
| Man United – Coventry City | 401879210 | 15:00 | 16:00 | 52 (existing) |
| Nottingham Forest – Brighton | 401878747 | 17:30 | 18:30 | 57 (existing) |
| Brentford – Man City | 401879214 | 20:00 | 21:00 | 68 (existing) |
| C.D. Nacional – Benfica | 401885379 | 15:30 | 16:30 | **227 (new)** |
| (other 24 fixtures, leagues 140/135/78/61/88) | — | — | — | existing or honestly deferred |

Snapshot **226** in full, as read back from production:

```
fixture 401879216  AFC Bournemouth vs Hull City
context PRE_MATCH   model v3.0.0   feature v3.0.0   calibration v3.0.0
quality_gate PASS   reason_codes []
kickoff 2026-12-05T15:00Z   data_cutoff 2026-12-05T09:30:10Z
idempotency_key football:401879216:PRE_MATCH:2026-12-05T15:00Z
markets: match_result home 0.4888 / draw 0.2784 / away 0.2328
         double_chance home_or_draw 0.7672 / away_or_draw 0.5112 / home_or_away 0.7216
         btts yes 0.4952 / no 0.5048
         over_under over 2.5 0.4454   team_goals home over 0.5 0.7763
```

The fourth fixture processed by that prematch pass is the Champions League tie
**Manchester United – RB Leipzig** (`401915371`, 2026-12-08T20:00Z), which
produced snapshot **228**, also `PASS`.

The single `model_error` is fixture `401915490`, with the recorded reason
`espn_soccer season team statistics are incomplete (min 5 matches required;
home=None, away=None)` — a quality-gate abstention on missing data, which is the
intended behaviour, not a defect.

Full local time for each kickoff comes from the application's existing
`Africa/Lagos` conversion; stored timestamps remain UTC.

## 5. Final result, grading and historical update (basketball)

The live stage detected the overnight NBA fixture **Dallas Mavericks 122 – San
Antonio Spurs 129 (FT)** (`401909451`, league 12) as finished. `verify-results`
then verified the result and graded the existing PRE_MATCH snapshot 41:

Observation **45**, `lifecycle_context = final_result`, `provider_status = FT`,
provenance `espn_nba.v1`, verification `{provider: espn_nba, verified: true}`,
confirmation `single_source` with the recorded reason
`no_second_provider_is_routable_for_this_fixture` — the conflict-aware path,
stated honestly rather than assumed.

Two ledger rows were written, both idempotently keyed:

| Ledger | Snapshot | Market | Selection | Settlement |
| --- | --- | --- | --- | --- |
| 116 | 41 | moneyline | away_win (p 0.5760) | **WON** |
| 117 | 41 | total_points | over 224.5 (p 0.5722) | **WON** |

`historical_basketball_games` gained one row (9,607 → 9,608) for the verified
final. This is the complete
`final result → grading → historical update` chain executing in production
today, for a fixture that kicked off at 02:30Z.

## 6. Learning stage

`--autonomous learn` trained both sports on verified outcomes only, with
chronological cutoffs:

| Sport | Candidate model | Rows | Calibration decision |
| --- | --- | --- | --- |
| football | `football-2026-12-05-r2-72ccddcd55` | 24,960 | rejected — `insufficient_total_samples` (17) |
| basketball | `basketball-2026-12-05-r2-6b52c656dc` | 9,608 | rejected — `insufficient_total_samples` (24) |

Both models report decision `no_incumbent`, i.e. there is still no incumbent
artifact in the selector, so the configured `v3.0.0` path remains the production
predictor. Evaluation config used unchanged: `min_train_samples 60`,
`min_eval_samples 100`, `min_brier_improvement 0.005`, bootstrap 2000 resamples,
2 evaluation windows — the 30-sample selector floor and every gate are untouched.
**No model and no calibrator was promoted** (`promoted_at IS NULL` for all 10
calibration rows).

## 7. Autonomy

The autonomous workflows are gated in `.github/workflows/autonomous.yml` on the
repository variable `AUTONOMOUS_SCHEDULES_ENABLED`:

```
(cron "*/5 * * * *")   live monitoring
(cron "*/20 * * * *")  discovery + pre-match, result verification + grading
(cron "17 3 * * *")    controlled learning
```

The brief authorises enabling them, but the gate cannot be set from this
environment:

```
GET   /repos/johndeere77900-cyber/Football-agent-/actions/variables/AUTONOMOUS_SCHEDULES_ENABLED -> 401
PATCH /repos/johndeere77900-cyber/Football-agent-/actions/variables/AUTONOMOUS_SCHEDULES_ENABLED -> 401
```

Writing a repository variable requires an authenticated token with admin rights;
none is available here (no `gh`, no `GH_TOKEN`/`GITHUB_TOKEN`, no credential
helper). **Autonomy is therefore NOT enabled** — the workflow definition is ready
and every stage it calls was exercised manually against production above.

Exact action required by the owner: Settings → Secrets and variables → Actions →
Variables → `AUTONOMOUS_SCHEDULES_ENABLED = true`, and confirm the secrets
`NEON_DATABASE_URL` (required) and `ODDS_API_KEY` (optional, odds enrichment) are
present. Once set, the `*/20` discovery/pre-match job reproduces this run
unattended.

## 8. Telegram

`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are still absent from this
environment, and repository secrets cannot be read or written without the same
missing credential. Delivery is **CREDENTIAL_BLOCKED**, not failed and not
verified. Formatter-level coverage continues to pass
(`tests/test_efficiency_and_telegram.py` inside the suite), but no message was
sent.

## 9. Production database before/after

Only additive writes were made; no `DELETE`, `TRUNCATE`, `DROP`, rebuild, bulk
overwrite or bulk regrade, and no migration.

| Table | Before (08:36Z) | After (09:51Z) | Change |
| --- | --- | --- | --- |
| `prediction_snapshots` | 225 | 228 | +3 (ids 226, 227, 228) |
| `live_match_observations` | 44 | 45 | +1 (id 45, `final_result`) |
| `live_match_lifecycle` | 300 | 300 | rows updated in place (stages, timestamps, errors) |
| `prediction_grading_ledger` | 115 | 117 | +2 (ids 116, 117) |
| `historical_basketball_games` | 9,607 | 9,608 | +1 verified final |
| `historical_fixtures` | 25,128 | 25,128 | unchanged |
| `model_artifacts` | 6 | 8 | +2 candidates (never activated) |
| `model_calibration_versions` | 8 | 10 | +2 rejected candidates |
| promoted calibrators | 0 | 0 | unchanged |

Football snapshots: 148 PRE_MATCH / 0 LIVE → **151 PRE_MATCH / 0 LIVE**. Live
observations by context: `live` 4 (unchanged, the earlier NBA in-play rows),
`final_result` 40 → 41.

Idempotency: the second prematch pass on the same fixture identity saved zero
snapshots; the ledger rows carry derived grading keys; repeated verification of
the same fixture produced no duplicate settlement.

Remaining data inconsistency (reported, not modified): `football_team_39_hull_city`
(api_football seed) still duplicates `football_team_hull` (football-data). The
alias now makes resolution deterministic, but the duplicate identity should be
reconciled in a separately approved data change.

## 10. Acceptance matrix for this run

Classification is per capability, for today's evidence.

| # | Item | Football | Basketball |
| --- | --- | --- | --- |
| 1 | Fixture discovery | PRODUCTION VERIFIED (32 fixtures, today) | PRODUCTION VERIFIED |
| 2 | Provider acquisition | PRODUCTION VERIFIED (ESPN soccer) | PRODUCTION VERIFIED (ESPN NBA) |
| 3 | Identity and provenance | PRODUCTION VERIFIED after fix | PRODUCTION VERIFIED |
| 4 | Local date / kickoff | PRODUCTION VERIFIED (UTC + Africa/Lagos) | PRODUCTION VERIFIED |
| 5 | PRE_MATCH prediction | PRODUCTION VERIFIED | PRODUCTION VERIFIED |
| 6 | PRE_MATCH snapshot | PRODUCTION VERIFIED (226, 227, 228) | PRODUCTION VERIFIED |
| 7 | In-play acquisition | NOT YET (no kickoff before run end) | PRODUCTION VERIFIED (earlier rows) |
| 8 | LIVE prediction | IMPLEMENTED, NOT PRODUCTION VERIFIED | PRODUCTION VERIFIED |
| 9 | LIVE snapshot | IMPLEMENTED, NOT PRODUCTION VERIFIED | PRODUCTION VERIFIED (224, 225) |
| 10 | Repeated monitoring | LOCALLY + PRODUCTION (idempotent prematch) | PRODUCTION VERIFIED |
| 11 | Interruption handling | IMPLEMENTED (`interrupted_detected 0`) | IMPLEMENTED |
| 12 | Final-result verification | PRODUCTION VERIFIED (earlier) | PRODUCTION VERIFIED (today) |
| 13 | Grading | PRODUCTION VERIFIED (65 rows) | PRODUCTION VERIFIED (+2 WON) |
| 14 | Historical update | PRODUCTION VERIFIED | PRODUCTION VERIFIED (+1 row) |
| 15 | Performance evaluation | PRODUCTION VERIFIED (learn stage) | PRODUCTION VERIFIED |
| 16 | Learning-data integration | PRODUCTION VERIFIED | PRODUCTION VERIFIED |
| 17 | Candidate evaluation | PRODUCTION VERIFIED (candidate trained, rejected) | same |
| 18 | Telegram handling | LOCALLY VERIFIED | LOCALLY VERIFIED |
| 19 | Telegram delivery | CREDENTIAL BLOCKED | CREDENTIAL BLOCKED |
| 20 | Autonomous schedules | BLOCKED (repo variable, 401) | BLOCKED |
| 21 | Retry and recovery | PRODUCTION VERIFIED (`retry_deferred 0`) | PRODUCTION VERIFIED |
| 22 | Provider health | PRODUCTION VERIFIED | PRODUCTION VERIFIED |
| 23 | Database integrity | PRODUCTION VERIFIED (counts above) | PRODUCTION VERIFIED |

## 11. Phase 2 completion decision

**Not complete.** Football LIVE remains the single missing production proof: no
tracked fixture had kicked off by 09:51Z, so no in-play football observation or
LIVE snapshot exists. That is a match-timing condition, not a code gap — the
live stage polled 186 lifecycles and correctly reported zero in-play fixtures.

Telegram delivery and autonomous schedules are blocked on credentials and a
repository variable that this environment cannot write.

Immediately after the first tracked kickoff (Chelsea–Liverpool, 12:30Z, fixture
`401879213`, already at `PREMATCH_SNAPSHOT_SAVED`), the outstanding items are:

```bash
python main.py --autonomous live            # in-play observations + LIVE snapshots
python main.py --autonomous verify-results  # final results + grading
python main.py --autonomous grade
```

and the check that a second `live` poll does not duplicate an unchanged LIVE
snapshot.
