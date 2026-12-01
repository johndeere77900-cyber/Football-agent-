# Active Acquisition Architecture

This document describes the acquisition architecture the bot actually runs, the
providers retired from active operation, the integrations that remain
historical-only, and the boundaries that keep a retired provider from becoming a
hidden fallback.

## 1. Active providers

| Sport | Provider | Discovery | Pre-match | Live | Final result | Credentials |
| --- | --- | --- | --- | --- | --- | --- |
| Football | `espn_soccer` (`site.api.espn.com`) | yes | yes | yes | yes | none |
| Football | `fotmob` (`fotmob.com/api/data`) | yes | yes | no (unverified) | yes | none |
| Basketball | `espn_nba` (`site.api.espn.com`) | yes | yes | yes | yes | none |

`provider_registry.PROVIDERS` is the authoritative capability table. Only
entries whose capability is `verified` and whose competition is configured can be
routed to. Both remaining providers are keyless, so no API secret is required for
discovery, pre-match features, live observation or result verification.

### Per-field preference (`fixture_merger`)

* fixtures / kickoff / status / score — `espn_soccer`, then `fotmob`
* statistics — `fotmob`, then `espn_soccer`
* xG — `fotmob` only
* possession — `fotmob`, then `espn_soccer`
* basketball (all fields) — `espn_nba`

Discovery queries **every** eligible provider for a day and merges per field with
field-level provenance. It never averages observations, never overwrites a
higher-ranked observation with a lower-ranked one, and records conflicts instead
of resolving them silently.

### Pre-match features

`main._provider_prematch_features()` derives season goal averages, recent form and
head-to-head from the *same provider's* own team history:

* `live_providers.espn_soccer_team_matches()` — ESPN team schedule
* `live_providers.fotmob_team_matches()` — FotMob team fixtures
* `live_providers.espn_nba_team_scoring()` — ESPN NBA team schedule, completed
  games strictly before kickoff only

Only matches from the fixture's own competition season and strictly before
kickoff are counted. A provider that cannot supply the minimum sample produces an
explicit insufficiency, never a filled-in value. Basketball pre-match history is
reconstructed from stored games (`historical_basketball_features`) or supplied by
the caller; no retired provider is queried.

## 2. Retired from active operation

* **API-Football** (`api-sports.io`, `API_FOOTBALL_KEY`)
* **football-data.org API** (`FOOTBALL_DATA_API_KEY`)
* **API-Basketball** (`api-sports.io`, `API_BASKETBALL_KEY`)

Removed from: `provider_registry.PROVIDERS`, `fixture_merger` field preferences,
`fixture_merger.default_adapters`, `live_lifecycle` live index/result adapters,
`main.predict_fixture`'s active branch, `basketball_model`'s statistics fallback,
Telegram provider telemetry and health text, the `autonomous.yml` and
`telegram_webhook.yml` workflows (the worker no longer requires
`API_FOOTBALL_KEY`), and `config.LEAGUE_NAME_TO_ID` is now the only place a
competition name is resolved.

### The explicit legacy boundary

`data_resolver.DataResolver` (the old two-route API-Football → football-data.org
resolver) still exists because historical acquisition, backtesting fixtures and
manual CLI diagnostics are preserved contracts, and rewriting them is out of
scope. It is **fail-closed by default**:

```python
DataResolver()  # RuntimeError: retired provider; set ENABLE_RETIRED_PROVIDER_RESOLVER=1
```

The only callers that set `ENABLE_RETIRED_PROVIDER_RESOLVER=1` are:

* `.github/workflows/daily.yml` (legacy manual football pipeline)
* `.github/workflows/historical.yml` (historical acquisition)

The autonomous lifecycle, the Telegram worker and `live_lifecycle` never set it,
so a retired provider cannot be reached from active operation. Running discovery
or prediction with the flag unset yields an explicit
`failure_stage="provider_retired"` instead of an API-Football call.

## 3. Historical-only integrations (preserved)

| Integration | Role |
| --- | --- |
| `football_data_csv` (football-data.co.uk CSV) | historical results/statistics only |
| `openfootball` (JSON/TXT) | historical fixtures and results |
| `openligadb` | Bundesliga historical fixtures |
| `fbref` / `soccerdata` | historical statistics (automated access previously 403) |
| `sofascore` | unavailable — HTTP 403; access controls are never bypassed |

These are marked `historical_only`/`unavailable` in the registry. They are never
returned for a current observation. Historical rows that carry a retired
provider's provenance stay readable and are not rewritten.

## 4. Telegram date and kickoff policy

* A date typed by the user (`today`, `tomorrow`, a weekday, `YYYY-MM-DD`) is a
  **local calendar date** in `config.PREDICTION_TIMEZONE` (default
  `Africa/Lagos`).
* `time_utils.local_date_interval_iso()` converts it to a half-open UTC interval
  (`[local midnight, next local midnight)`) for the lifecycle query
  (`lifecycle_storage.list_lifecycles(kickoff_on=...)`).
* A kickoff is an absolute instant and is stored unchanged. Nothing shifts a
  stored timestamp and no fixed day offset is applied.
* Both sports display the same way: the date is the kickoff's local calendar
  date and the time is the local clock with a zone suffix
  (`2026-12-02, 20:30 WAT`). Basketball previously sliced the raw UTC text
  (`23:30 UTC`), which printed the previous local day's clock beside a local
  date around local midnight.
* Fixtures are ordered by kickoff (`ORDER BY kickoff_at ASC`) and a listing only
  returns rows whose kickoff actually falls in the requested local window.
* Canonical team ids (`football_team_39_541`) are identity machinery: they are
  never rendered as a club name, and an id-only canonical displays `Unknown`.

## 5. Production operation requirements

* `NEON_DATABASE_URL` — the lifecycle database. The Telegram worker and the
  autonomous stages must point at the **same** deployment.
* `ODDS_API_KEY` — optional, market odds only.
* `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` — Telegram transport only.
* `AUTONOMOUS_SCHEDULES_ENABLED` (repository variable) — gates the scheduled
  runs. Without it only manual `workflow_dispatch` runs discovery.
* No API-Football, football-data.org or API-Basketball secret is required, and
  none is read by the operational workflows.

## 6. Operational reality (verified 2026-11-30)

Production (`live_match_lifecycle`) held 44 rows, all dated 2026-11-08/09:
35 football `TRACKED` on `espn_soccer`/`fotmob`, 7 basketball `TRACKED` on
`espn_nba`, 2 football `DISCOVERED`. None fell inside the next 14 days; there were
0 live observations and 0 prediction snapshots. The identity table carries
4,556 football names (mostly under the retired providers) and 59 basketball names
under `espn_url`; no `espn_soccer`/`fotmob`/`espn_nba` provider mappings exist.

That combination explains the empty Telegram listing: discovery wrote rows only
for the two days it was ever run against production, and the operational worker
never required the retired keys but did require `API_FOOTBALL_KEY` to start at
all. A fixture becomes `TRACKED` only when both teams resolve to a canonical
identity; the identity table resolves **by normalized name** across providers, so
teams already known from historical acquisition resolve, while a team absent from
the table stays `DISCOVERED` by design (identity never fabricates a canonical id).

## 7. Known gaps

* FotMob has no verified live feed; a FotMob-only fixture is tracked and can be
  graded from the day listing, but gets no in-play observations.
* ESPN has no bulk live endpoint; live monitoring polls the tracked fixture id.
* In-play basketball uses quarter, clock and score from the scoreboard only — no
  possession or live team statistics.
* A team that has never appeared in `team_identities` cannot become `TRACKED`
  until it is registered (by name resolution against existing identities, or by
  an explicit `team_identity.register_canonical_team_identity()` call).
* Provider coverage is limited to the twelve configured football competitions and
  the NBA. Nothing else is claimed.
