# Historical Data Layer & Backtest Architecture

This document describes the unified historical data and backtest architecture for football and basketball.

## Overview

The historical acquisition and backtesting pipeline is decoupled from live prediction execution to ensure point-in-time integrity and protect API quota:

```
    Football:  OpenFootball JSON -> OpenFootball Football.TXT
               -> OpenFootball internationals -> OpenLigaDB
               -> Football-Data.co.uk CSV -> SoccerData FBref
               -> SoccerData MatchHistory
    Basketball: ESPN URL scoreboards (monthly acquisition units)
               -> API-Basketball (retired; local opt-in only, ignored in production)
                ↓
    historical_sync.py (controlled multi-sport historical collector)
                ↓
    Neon PostgreSQL / SQLite Storage
      - `historical_fixtures` / `historical_basketball_games`
      - `historical_fixture_enrichment`
      - `historical_datasets` (manifests keyed by sport, league_id, season)
      - `backtest_runs` & `backtest_market_metrics`
                ↓
    backtest.py (database-first backtest engine)
                ↓
    prediction / reconstruction / market evaluation & experiment persistence
```

Live acquisition is separate from this historical layer and is documented in `SOURCE_INVENTORY.md` and `ACQUISITION_ARCHITECTURE.md`. ESPN Soccer and ESPN NBA publish a scoreboard-level live observation only (status, score and clock/period). The repository does not acquire detailed in-play statistics or an event timeline, so neither is used to build historical records or live predictions; a live prediction conditions stored pre-match expected goals on the observed clock, status and score, and missing values stay missing rather than becoming zero. Historical rows are never rewritten from a live observation.

API-Football and football-data.org are **not** historical football fixture acquisition providers, and neither is an active live-acquisition provider. Their clients and normalizers are retained only so historical provenance stays readable and an explicitly opted-in legacy run can still be reproduced; no operational entry point, scheduled workflow or Telegram operation reaches them. Historical statistical enrichment through API-Football is retired: use the keyless `football_csv_enrichment.py --apply` job. Basketball historical acquisition uses ESPN NBA scoreboards only; the API-Basketball fallback requires an explicit `ENABLE_RETIRED_PROVIDER_RESOLVER` opt-in and is never used by a workflow. That opt-in is refused in production (`ENVIRONMENT=production` or `REQUIRE_NEON`, either alone) by the shared `provider_retirement` gate. FotMob's public endpoints (`/api/data/matches`, `/api/data/matchDetails`, `/api/data/teams`) currently return HTTP 401, so no FotMob capability is routable: cached historical evidence and existing FotMob rows stay readable and unchanged, and missing xG/possession remains missing rather than being filled with zero.

### Approved football historical sources

| Provider | Source | Enabled coverage |
|---|---|---|
| `openfootball_json` | `raw.githubusercontent.com/openfootball/football.json` | Exact checked league-season files for Premier League, La Liga, Serie A, Bundesliga, Ligue 1, Eredivisie and Primeira Liga; Champions League 2019 and 2024 only |
| `openfootball_txt` | OpenFootball `champions-league`, `england`, `italy`, `south-america` repositories | Champions League 2019/2024, Europa League 2024, Premier League and Serie A; Conference League, EFL Cup, FA Cup, Coppa Italia, Libertadores and Brasileirao are parsed for diagnostics only because no authoritative competition id exists |
| `openfootball_internationals` | OpenFootball `internationals` repository | FIFA World Cup 2022, UEFA EURO 2020/2024, UEFA Nations League 2018-2025 |
| `openligadb` | `https://api.openligadb.de` | Bundesliga only, after exact `getavailableleagues/{season}` discovery |
| `football_data_csv` | `football-data.co.uk` | Existing configured domestic divisions |
| `soccerdata_fbref` | SoccerData / FBref | Existing configured competitions |
| `soccerdata_match_history` | SoccerData MatchHistory | Existing configured domestic competitions |

OpenFootball is CC0. OpenFootball JSON uses deterministic indexed SHA-256 fixture ids because the source has no native match ids; Football.TXT uses the same deterministic scheme; OpenLigaDB preserves its native `matchID`. Date-only source evidence is stored as technical midnight UTC with `date_precision="date"`, `kickoff_time_known` and timezone-unknown flags, so a midnight placeholder is never presented as an actual UTC kickoff.

OpenFootball limitations: men's senior internationals only; full-time results include extra time but not penalty-shootout scores; shootout evidence identifies the winner, not a shootout score; abandoned/annulled/awarded status is not reliably available; stage/round attribution is incomplete. International match results alone do not prove a complete tournament schedule. OpenFootball does not provide universal competition or season coverage, and a non-empty response is never treated as completion evidence.

Source-scoped storage validation reads only the approved cohort via `sources=`, so legacy `api_football` / `football_data_org` rows remain physically present but cannot satisfy or inflate approved coverage. A `mixed` writer row is admitted only when its record-level `provider_provenance.provider` is itself approved.

## Invariants & Rules

1. **NORMAL BACKTEST INVARIANT**:
   - `Neon/SQLite historical dataset` -> `zero external network calls`.
   - Backtests read strictly from database storage and fail closed if a dataset is missing, incomplete, or count-mismatched.

2. **HISTORICAL ACQUISITION ROUTES**:
   - Step 1 (Read-first persistence): Reuse a stored DB dataset when its manifest is `COMPLETE` **and** the persisted records independently pass structural coverage validation on a revalidation run, with no external calls.
   - Step 2 (Approved football route): `config.FOOTBALL_APPROVED_HISTORICAL_PROVIDERS` is the exact runtime order - OpenFootball JSON -> OpenFootball Football.TXT -> OpenFootball internationals -> OpenLigaDB -> Football-Data.co.uk CSV -> SoccerData FBref -> SoccerData MatchHistory. The resolver reads the same order from `sports_knowledge.provider_route()` and filters by competition and edition eligibility. Acquisition stops at the first source that supplies independently validated, sufficient coverage and continues to the next eligible source when a source fails or its data is structurally insufficient.
   - Sofascore is diagnostic-only and is never attempted automatically. Its metadata remains in the knowledge catalogue for controlled health checks.
   - Step 3 (Approved basketball route): ESPN URL scoreboards only (one independent coverage unit per NBA season month). API-Basketball is retired from active acquisition: its pagination block in `historical_sync.py` is reachable only with an explicit local `ENABLE_RETIRED_PROVIDER_RESOLVER` opt-in, which `historical_sync._retired_provider_opt_in()` ignores in a production environment. Without the opt-in the dataset is reported incomplete with `api_basketball_retired_provider`.
   - A successful HTTP request, a non-empty response, or the exhaustion of every approved provider never establishes complete historical coverage on its own.

3. **DISTINCT PROVIDER OUTCOMES**:
   - Each provider attempt records a distinct outcome: `SUCCESS`, `FAILED`, `MALFORMED`, `VALID_EMPTY`, `QUOTA_EXHAUSTED`, `INSUFFICIENT`, `ACCESS_DENIED`, `UNSUPPORTED_COVERAGE`, `RATE_LIMITED`, `TIMEOUT`, `NETWORK_ERROR`, `PARSER_ERROR`.
   - A provider failure does not prevent the next approved provider from being attempted, and an insufficient dataset stays `INCOMPLETE` even when every approved provider has been exhausted.

4. **COMPETITION LIFECYCLE vs ACQUISITION STATE**:
   - Competition lifecycle: `UPCOMING`, `ONGOING`, `COMPLETED`, `UNKNOWN`.
   - Provider acquisition state: `PENDING`, `RUNNING`, `INCOMPLETE`, `VALIDATED`, `FAILED`.
   - The two concepts are tracked separately and are never conflated. `acquisition_complete=true` is **not** equivalent to lifecycle completion.
   - Declared season windows and competition formats live in `config.COMPETITION_SEASON_WINDOWS` together with `COMPETITION_SEASON_COMPLETION_GRACE_DAYS`. Competitions absent from that map fail closed with lifecycle `UNKNOWN`, so a dataset is never promoted to `COMPLETE` on the strength of a generic calendar boundary plus non-empty records.

5. **COVERAGE UNIT METADATA**:
   - `expected_pages` / `pages_completed` are generic coverage units. The manifest also stores the `coverage_unit` label that describes what was actually counted:
     - `single_shot` - one acquisition pass for the persisted football dataset,
     - `espn_months` - one unit per ESPN monthly scoreboard request (nine per NBA season),
     - `api_pages` - the API-Basketball response pagination total.
   - Per-provider coverage is persisted alongside the aggregate so one provider's progress can never be presented with another provider's semantics. Nine ESPN monthly requests are never represented as one API page, and API pagination totals are never invented for ESPN.

6. **PROVIDER-SPECIFIC COMPLETION SEMANTICS**:
   - An ESPN month counts as successfully covered only when its request succeeded and its payload (including a genuinely empty payload) was validated; a failed or incomplete month leaves the dataset incomplete.
   - Successful ESPN coverage is resumable and preserved; a later failing month never discards prior valid coverage or persisted games.
   - Persisted games are re-validated after acquisition before a manifest is promoted to `COMPLETE`.

7. **API-FOOTBALL HISTORICAL BUDGET CEILING**:
   - `API_FOOTBALL_HISTORICAL_DAILY_BUDGET` (default 50, hard cap 50) bounds requests issued by the retained legacy API-Football *statistics/standings/form backfill* code. API-Football is retired from active operation, so that code only runs for an explicitly opted-in local legacy reproduction (never in production). Historical football fixture acquisition itself issues zero API-Football requests.
   - Omitted, invalid, zero, or negative `max_budget` parameters clamp to 50 for historical acquisition.
   - Basketball historical acquisition is bounded separately by `API_BASKETBALL_HISTORICAL_DAILY_BUDGET`.

8. **COMPLETE Datasets & Exact Budget Completion**:
   - A dataset marked `COMPLETE` bypasses acquisition completely (0 requests) unless the persisted data fails validation or `--refresh` is explicitly specified.
   - Reaching the exact final allowed credit quota slot on a successful final response allows a dataset to become `COMPLETE` provided all expected coverage units/games were successfully retrieved.

9. **Match Status & Score Policy (`historical_match_policy.py`)**:
   - Football: `FT`, `AET`, and `PEN` matches are completed historical matches.
   - Basketball: `FT` and `AOT` games are completed historical games.

### API-Football Score Field Semantics & Settlement Policy
API-Football payloads contain both top-level `goals` and nested `score` objects:
- `goals`: `{home, away}` — The authoritative total match goals after 90 or 120 minutes of play (excluding penalty shootout kicks). Used for Over/Under totals, BTTS, team goals, Elo ratings, and H2H/recent form calculations.
- `score.fulltime`: `{home, away}` — The 90-minute regulation-time score. Used strictly for 1X2 market settlement.
- `score.extratime`: `{home, away}` — Goals scored specifically during extra time in knockout fixtures.
- `score.penalty`: `{home, away}` — Goals scored during penalty shootouts. **Penalty shootout kicks are never counted as match goals** for 1X2, Totals, BTTS, Elo, or form calculations.

10. **Multi-Sport Identity**:
    - Manifests are keyed by `(sport, league_id, season)` preventing collision between football league 12 and basketball league 12.

11. **Empty-Page Acquisition Policy**:
    - An empty payload (`response: []`) cannot mark a dataset `COMPLETE` by itself. `valid_fixtures_count > 0` and `final_stored_count > 0` remain strictly required, so empty queries stay `INCOMPLETE`.
    - Conversely, a legitimate empty period is not a failure when the source request succeeded and coverage is known: empty counters are persisted in the manifest and preserved across resumable runs, and are only treated as legitimate for months/pages whose request outcome was recorded as successful.

12. **Backtest Experiment Recording**:
    - Backtest results, market-level metrics (Brier score, log loss, calibration/ECE), sample sizes, and seed details are permanently recorded in `backtest_runs` and `backtest_market_metrics`.

## CLI Commands

To verify persisted historical datasets:
```bash
# Queue mode verification (checks all target seasons across configured leagues)
python3 main.py --verify-historical-datasets --historical-queue --seasons 2020 2021 2022 2023 2024 2025 2026

# Single dataset verification (requires --sport and --league)
python3 main.py --verify-historical-datasets --sport football --league 39 --seasons 2024
python3 main.py --verify-historical-datasets --sport basketball --league 12 --seasons 2024
```

To check historical dataset manifest status:
```bash
python3 main.py --dataset-status --sport football --league 39 --season 2024
python3 main.py --dataset-status --sport basketball --league 12 --season 2024
```

To sync historical data:
```bash
python3 main.py --historical-sync --sport football --league 39 --season 2024 --with-enrichment
python3 main.py --historical-sync --sport basketball --league 12 --season 2024
```

Football historical sync requires no football API keys: it uses the direct downloadable CSV source and SoccerData. Basketball historical sync uses ESPN scoreboards only. The retired API-Basketball fallback would need `API_BASKETBALL_KEY`, and it is reachable only through the local only `ENABLE_RETIRED_PROVIDER_RESOLVER` opt-in, which is ignored in production — no workflow sets either.

To run database-first backtests:
```bash
python3 main.py --backtest --sport football --league 39 --season 2024 --sample 50
python3 main.py --backtest --sport basketball --league 12 --season 2024 --sample 50
```

To view past backtest run history:
```bash
python3 main.py --backtest-history
```

To reconcile manifests without writing to the database:
```bash
# Every football manifest, stored count, source, invalid/duplicate rows,
# participant universe, structural coverage and exact blocker.
python3 main.py --report-football-reconciliation

# Every NBA manifest, source and phase breakdown, missing-phase records,
# regular-season expectation, coverage units and exact blocker.
python3 main.py --report-basketball-reconciliation

# Exact persisted (source, event_id) comparison with fresh ESPN evidence.
# The report is read-only; the normal ESPN-first sync applies enrichable phase
# metadata and never infers a phase from a date.
python3 main.py --report-nba-phase-recovery --seasons 2019 2020 2021 2022 2023 2024 2025 2026
```

## Completion invariant

A historical dataset can only be marked `COMPLETE` when all of the following hold.
The same invariant is applied by fresh acquisition, resumed acquisition and
read-only revalidation, so no path accepts what another path rejects.

- The persisted records for the sport/league/season exist, and the manifest
  `fixture_count` equals the persisted record count. The database is the source of
  truth, so a fabricated or stale count can never promote a dataset.
- Every persisted record re-validates: canonical team identities, valid kickoff,
  completed status, valid scores and unique source-scoped identities.
- Acquisition coverage units are complete (`expected > 0`, `completed == expected`)
  and at least one provider finished with a `VALIDATED` outcome.
- `rejected_count == 0`.
- Empty coverage units are accepted only when a provider recorded them as a
  legitimate no-games period. An empty response on its own proves nothing.
- The competition lifecycle is independently `COMPLETED`.
- After the write, the persisted manifest is re-read and reconciled against the
  persisted records; a mismatch reverts the dataset to `INCOMPLETE`.

Competition lifecycle (`UPCOMING` / `ONGOING` / `COMPLETED` / `UNKNOWN`) is kept
separate from acquisition state (`PENDING` / `RUNNING` / `INCOMPLETE` /
`VALIDATED` / `FAILED`). Season windows are declared per competition in
`config.COMPETITION_SEASON_WINDOWS`, with authoritative per-season overrides in
`config.COMPETITION_SEASON_WINDOW_OVERRIDES` (for example the COVID-extended
2019-20 NBA season, suspended in March 2020, resumed in the Orlando bubble and
finished in October 2020, and the late-starting 2020-21 season). Season labels are
parsed from `2019`, `2019/2020`, `2019/20`, `2019-20` and the en/em dash forms. A
competition with no declared window fails closed with lifecycle `UNKNOWN`.

## Basketball coverage units and expected season coverage

- ESPN monthly scoreboards are the acquisition units: nine for a standard NBA
  season and thirteen for the COVID-extended 2019-20 season, whose resumption
  months must also be acquired. ESPN months are never reported as API pages.
- API-Basketball pagination (retired, local opt-in only) is tracked separately in
  its own units, from the provider's own paging metadata.
- The NBA's published regular-season game totals
  (`config.NBA_EXPECTED_MIN_REGULAR_SEASON_GAMES`) are the independent expected
  season coverage. A season with no established expectation, or a dataset below
  the expected total, fails closed and stays incomplete.
- A month whose request succeeded but which contains no games is recorded as a
  verified empty coverage unit, never as a failure and never as acquired games.
- A previously `COMPLETE` dataset whose lifecycle or coverage no longer verifies is
  marked `INCOMPLETE` with an accurate reason and resumed, without deleting valid
  records.

## Persistence batching

Football fixtures are inserted and enriched with one bounded read and batched
`executemany` writes per page. Basketball games use the same pattern: one
bounded pre-read per page, one batched insert for new `(source, game_id)` rows,
and one batched update for additive metadata enrichment. A phase-recovery run
over thousands of persisted NBA games therefore does not perform one query per
game. The merge contract is unchanged: identity, date, scores and completed
status are preserved; only missing or explicitly unclassified metadata is filled;
conflicting values are reported and the stored value is kept.

## Reconciliation status vocabulary

A `COMPLETE` manifest is an assertion, not independent evidence. Both manifest
reconciliation reports re-read the persisted rows and report an inconsistent
`COMPLETE` claim as a blocker. Missing phase metadata is reported as
`season_type_metadata_missing`; a missing regular-season total as
`expected_season_coverage_unavailable`; a short regular season as
`regular_season_coverage_insufficient`; and incomplete provider units as
`provider_coverage_units_incomplete`. None of these is promoted to a pass.

## Queue budget behaviour

When a sport's acquisition budget is exhausted, the remaining datasets for that
sport are skipped for the rest of the run (recorded as `INCOMPLETE` with
`quota_budget_stopped`), while the other sport's independent budget continues to be
processed.

## Logical and physical football fixture reads

`get_historical_fixtures()` and `get_team_historical_fixtures()` return the
logical analytical dataset by default: rows annotated with
`reconciliation_metadata.legacy_duplicate_candidate = true` are excluded. Pass
`include_reconciliation_candidates=True` only for raw inventory, manifest
reconciliation or duplicate audits. `get_historical_fixture_count()` is always the
physical database count; manifest count validation therefore remains physical.

The football reconciliation report reports physical rows, eligible rows,
annotated candidates, unmarked duplicate groups and ambiguous identities as
separate facts. Annotated candidates are retained, never deleted by an analytical
read.

## Persisted-only NBA revalidation

Before a new provider acquisition, the basketball sync reconstructs completion
evidence from persisted games: count, identities, structural validity, phase,
exact ESPN monthly coverage, monthly NBA verification and the configured
regular-season expectation. The report exposes
`persisted_revalidation_eligible`, the exact blocker, whether another provider
request is necessary, and provider-specific expected/completed units. A failed
fallback that persisted no games cannot invalidate a verified ESPN dataset.

The active season remains incomplete for its lifecycle reason. Non-final ESPN
events are reported as `events_non_final`, not malformed records or failed
coverage units, and no phase or expected total is inferred from dates.

Monthly evidence is also checked against the provider's season-specific offsets.
Every expected month key must occur exactly once, with successful status, NBA
competition verification and a valid event count. Accepted, rejected and
non-final event counters are reconciled against the month total; rejection reasons
must sum to the rejection count. Historical `event_not_final` rejections and the
newer `events_non_final` counts block a completed season's promotion until a
controlled provider refresh resolves them. The active season keeps its lifecycle
blocker instead of being classified as malformed. The reconciliation report
exposes the expected/actual month sets, rejection totals and reasons, consistency
result and exact promotion blocker.

## Authenticated historical evaluation export manifests

`historical_dataset_pipeline.py` signs every evaluation-dataset export with an
HMAC-SHA256 `export_manifest` using keys configured only through external
environment variables (`FOOTBALL_DATASET_MANIFEST_KEY`,
`FOOTBALL_DATASET_MANIFEST_KEY_ID`, and the optional rotation ring
`FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS`). The manifest binds the complete
record, excluded-record, identity-snapshot and candidate-artifact checksums,
dataset fingerprint, content checksum, schema version, sport, export identity,
counts and source database metadata.

The pipeline has four separate stages: read-only export, authenticated local
dataset verification, baseline reconstruction, and future production
persistence. The local stage is verification, not database import: it reads one
local file, opens no database connection and persists nothing. The CLI command
is `verify` (`import` remains a compatibility alias, and
`import_dataset_file()` remains an alias for `verify_dataset_file()`).

The export refuses to run unless the session and its transaction are both
read-only before any identity or data query, and unless the role has no write
privilege on any relation, schema or sequence in any non-system schema, no
write-capable role attribute, no role membership - direct or nested - and no
ownership of any non-system object. The role closure is followed recursively, so
an elevated privilege inherited through a nested membership also refuses the
export. The role must also hold no database-level `TEMP` privilege on the
exported database, whether granted directly, inherited through a membership or
held through `PUBLIC`; PostgreSQL grants `TEMP` to `PUBLIC` by default, so the
read-only role owner must run `REVOKE TEMP ON DATABASE <database> FROM PUBLIC`
and grant nothing back. The required tables are matched by their
schema-qualified identity (`public.historical_fixtures`,
`public.historical_basketball_games`, `public.team_identities`,
`public.model_artifacts`) and the data statements use the same qualified names.
A failed read-only setup fails closed; there is no read-write fallback. The
exporter never commits, and a failed rollback fails closed: a completed export
is refused when its rollback fails, and a failed export keeps its original
exception with the rollback failure attached as a note.

Verification, validation, quality reports and the offline comparator fail closed
when keys or signatures are missing, invalid or untrusted; the comparator
re-verifies the signed envelope at its boundary and rejects raw legacy rows by
default. See `BASELINE_EQUIVALENCE_2026-12.md` section 6 for key setup, storage,
rotation and limitations. No production export or database write is performed by
the offline pipeline, and `.github/workflows/dataset_export.yml` is manual only.

## Enrichment field quality

Enrichment completion is measured from usable per-fixture statistics, not row
count. The enrichment table stores typed values, `field_mask` and
`provider_version`; reads restore missing values from those columns. A same-source
refresh keeps its authoritative values, while an empty or partial payload cannot
erase an existing verified value. `football_data_csv` is recognized, and xG is
reported unavailable when no verified xG source exists. Backtest enrichment uses
the same additive merge contract as persisted fixtures.
