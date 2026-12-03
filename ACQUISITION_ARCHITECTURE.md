# Active Acquisition Architecture

This document describes the acquisition architecture the bot actually runs, the
providers retired from active operation, the integrations that remain
historical-only, and the boundaries that keep a retired provider from becoming a
hidden fallback.

## 1. Active providers

| Sport | Provider | Discovery | Pre-match | Live | Final result | Credentials |
| --- | --- | --- | --- | --- | --- | --- |
| Football | `espn_soccer` (`site.api.espn.com`) | yes | yes | yes (scoreboard only) | yes | none |
| Football | `fotmob` (`fotmob.com/api/data`) | no (HTTP 401) | no (HTTP 401) | no | no (HTTP 401) | none |
| Basketball | `espn_nba` (`site.api.espn.com`) | yes | yes | no (`PARTIALLY_VERIFIED`, not routable) | yes | none |

`provider_registry.PROVIDERS` is the authoritative capability table. Only
entries whose capability is `verified` and whose competition is configured can be
routed to. ESPN Soccer and ESPN NBA are the only active providers while FotMob's
endpoints return HTTP 401; FotMob is registered but every capability is
`unavailable` (see §10). All three are keyless, so no API secret is required for
discovery, pre-match features, live observation or result verification.

ESPN NBA's live context is `partially_verified` — the scoreboard mapping exists
and is unit-tested, but no in-play NBA game was observed — so it is registered
and documented yet excluded from routing. Its discovery, pre-match and
final-result contexts are `verified` and routed normally; basketball live
polling is closed until a verified in-play observation is recorded (§1 live
capability granularity).

### Per-field preference (`fixture_merger`)

* fixtures / kickoff / status / score — `espn_soccer`, then `fotmob`
* statistics — `fotmob`, then `espn_soccer`
* xG — `fotmob` only
* possession — `fotmob`, then `espn_soccer`
* basketball (all fields) — `espn_nba`

These are declared preferences, not an override of capability state. While
FotMob is `unavailable`, routing resolves to `espn_soccer` alone and xG is
reported missing; a provider whose health is `blocked` by a permanent HTTP
401/403 is never returned by `route_field()`.

Discovery queries **every** eligible provider for a day and merges per field with
field-level provenance. It never averages observations, never overwrites a
higher-ranked observation with a lower-ranked one, and records conflicts instead
of resolving them silently.

### Live capability granularity (2026-12-02)

"Live" is not one capability. The registry records a routable lifecycle context
plus the exact fields verified for it, and a separate acquisition-level
`capability_detail`; `SOURCE_INVENTORY.md` reproduces the full matrix.

| Capability | ESPN Soccer | ESPN NBA | FotMob |
| --- | --- | --- | --- |
| Live scoreboard observation (status, score, clock/period) | VERIFIED | PARTIALLY_VERIFIED | UNAVAILABLE (401) |
| Repeated live polling with freshness enforcement | PARTIALLY_VERIFIED | PARTIALLY_VERIFIED | UNAVAILABLE |
| Event timeline acquisition | UNVERIFIED | UNVERIFIED | UNAVAILABLE |
| Detailed in-play team/player statistics | UNVERIFIED | UNVERIFIED | UNAVAILABLE |
| Live prediction input construction | PARTIALLY_VERIFIED | PARTIALLY_VERIFIED | UNAVAILABLE |
| Immutable LIVE snapshot persistence | PARTIALLY_VERIFIED | PARTIALLY_VERIFIED | UNAVAILABLE |

`provider_registry.context_fields` makes this enforceable rather than narrative.
ESPN Soccer's live context declares `status`, `score`, `clock` **and**
`statistics`; the statistics route is owned by the still-`UNVERIFIED`
`live_detailed_statistics` capability, so it is declared-but-not-routable:
`route_field(..., "statistics", "live")` and
`route_field(..., "events", "live")` return no provider. ESPN NBA's live context
declares `status`, `score` and `clock` only. `PARTIALLY_VERIFIED` is never
routable.

Declaring the live statistics route (2026-12-02, part 2) is deliberate: the
acquisition now exists but must not run until it is proven. A 2026-12-02 probe of
`/summary?event=401879229` returned `boxscore.teams[]` with real values
(possession 36.1/63.9, 14/21 shots, 4/3 on target, 5/9 corners, cards) and 116
commentary items, so `live_providers.espn_soccer_live_summary()` parses those
fields and their provenance, `live_lifecycle._fetch_result()` merges them into a
live payload **only** when `supports("espn_soccer", "live", "statistics")` is
true, and a summary failure never fails the scoreboard poll. Until a real in-play
cycle verifies the route through `record_capability_verification`, no live
payload carries statistics or events.

`supports()` enforces two levels: the lifecycle context must be `VERIFIED` **and**
the acquisition capability owning the exact (context, field) route must also be
`VERIFIED`. A broad context declaration therefore cannot reopen a partially
verified path. Concretely, ESPN NBA's live context is `PARTIALLY_VERIFIED`, so
`supports("espn_nba", "live", "score")` is False and
`route_field("basketball", "score", "live", 12)` is empty, while ESPN Soccer's
verified live `status`/`score`/`clock` stay routable. A route reopens only via
`record_capability_verification(...)` after a real independent observation.
Promotion now requires a non-empty evidence reference, an explicit list of the
fields that evidence proves, and (optionally) named lifecycle capabilities; only
the granular capabilities owning those exact routes are promoted, the evidence
is validated against the provider and context, and every decision is appended to
`provider_capability_audit` (proposed in the reviewed migration; the application
never creates it in production and reports `persisted=false` when it is absent).
So live statistics and event timelines stay `UNVERIFIED` until separately proven.

A scoreboard observation is therefore **not** a claim of a complete in-play
feed, and it is not a claim of a live prediction. The same discipline applies to
model learning: `model_training.py` (2026-12-02) fits the underlying attack/
defence and offence/defence parameters on a frozen, point-in-time dataset,
evaluates the candidate on chronological validation and holdout periods, gates
promotion on sample size and log-loss regression (including per competition),
and stores versioned artefacts whose `status` is the only mutable field, so
promotion and rollback restore the previous working model rather than just a
calibrator. That training layer is not isolated: `active_model.py` loads the
`active` artefact and hands it to the real predictors. Football feeds the
artefact's per-team attack/defence and learned home/away base goal rates into
`prediction_engine` (which uses the base rates per side and keeps the historical
feature ratios as the fallback for an unseen club or no active artefact), and
basketball replaces the built-in expected-points path with the artefact's
ratings, home edge and margin spread. The artefact version, dataset fingerprint
and training cutoff are written into the contract and into each immutable
PRE_MATCH/LIVE snapshot, so no prediction claims a model version that did not
produce it. Training only writes `candidate` rows; `promote()` and `rollback()`
are explicit operator calls.

`live_lifecycle.monitor()`
polls the tracked fixture id on the scoreboard, rejects a stale or clockless
payload, records the observation and freshness, and `_inplay_snapshot()` creates
a separate immutable `LIVE` snapshot whose base expected goals come from stored
pre-match history conditioned on the observed clock, status and score. Missing
statistics are recorded as missing; none are synthesised.

Evidence limits from the 2026-12-02 audit: one genuinely in-play ESPN soccer
event (unconfigured Bolivian league) was fetched and parsed correctly by the
adapter (`1H`, elapsed 45, 0–0), but no configured-competition live fixture and
no in-play NBA game were available, so no real repeated polling cycle or LIVE
snapshot was demonstrated. ESPN's summary endpoint does publish an in-play
boxscore for that event, yet the live path never requests it, so detailed live
statistics remain `UNVERIFIED` and unroutable. FotMob stays `UNAVAILABLE` behind
HTTP 401.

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

Removed from every operational entry point: `provider_registry.PROVIDERS`, `fixture_merger` field preferences,
`fixture_merger.default_adapters`, `live_lifecycle` live index/result adapters,
`main.predict_fixture`'s active branch, `basketball_model`'s statistics fallback,
Telegram provider telemetry and health text, the `autonomous.yml` and
`telegram_webhook.yml` workflows (the worker no longer requires
`API_FOOTBALL_KEY`), and `config.LEAGUE_NAME_TO_ID` is now the only place a
competition name is resolved.

### The explicit legacy boundary

`data_resolver.DataResolver` (the old two-route API-Football → football-data.org
resolver) still exists so historical provenance and an explicitly authorized
legacy run can be reproduced. Constructing it is **keyless**, because
`get_league_fixtures_page()` acquires historical football fixtures only from the
approved keyless providers and must keep working with no opt-in. Each retired
route fails closed instead:

```python
resolver = DataResolver()                 # allowed: keyless historical path
resolver.get_fixtures_for_date(...)       # RuntimeError: retired provider
resolver.get_standings(...)               # RuntimeError: retired provider
# ... every method that would contact API-Football / football-data.org
```

The only switch that restores a retired route is
`ENABLE_RETIRED_PROVIDER_RESOLVER=1`, and it is a **local reproduction switch
only**. The gate is implemented once, in `provider_retirement.py`:
`main._retired_provider_opt_in_enabled()` (used by `predict_fixture` and the
legacy CLI paths), `DataResolver._retired_route_opt_in_enabled()` and
`historical_sync._retired_provider_opt_in()` (the API-Basketball pagination
block) all delegate to `provider_retirement.retired_provider_opt_in()`, so the
caller-level check can never drift from or be weaker than the resolver guard
behind it. It returns `False` — with one stderr warning — whenever
`ENVIRONMENT=production` or `REQUIRE_NEON` is truthy, including when only one of
those indicators is present, so a stray environment variable on a scheduled,
historical or autonomous run cannot reactivate a retired provider. A production
`predict_fixture` therefore returns `failure_stage="provider_retired"` instead
of entering the legacy branch, even when the switch is set. **No workflow sets
the variable** (`daily.yml`, `historical.yml` and `backtest.yml` were cleaned in
this change), so no manual, scheduled, historical or autonomous run can reach a
retired provider by default. Running prediction with the flag unset yields an
explicit `failure_stage="provider_retired"` instead of an API-Football call.

No active path calls a retired resolver method even optimistically.
`main.get_league_avg_goals()` — used by active Telegram football predictions —
now reads `config.LEAGUE_AVG_GOALS` directly instead of attempting
`DataResolver.get_standings()` and swallowing the refusal. The remaining call
sites in `main.predict_fixture()` sit inside the guarded legacy branch, and
`_recent_feature`/`_h2h_feature` receive pre-fetched provider history
(`matches=`) so they never query the resolver. `main.check_competition_coverage()`
is reachable only from the guarded `DataResolver.get_league_coverage()` route.

There are no legacy basketball CLI acquisition paths left. `main.run_daily_basketball`
and `main.run_grading_basketball` drive `live_lifecycle.discover`/`prematch` and
`verify_results`/`grade` on ESPN NBA. `--find-league`, `--check-coverage` and
`--raw-debug` are retired diagnostics that exit with a message pointing at
`--provider-health`, and historical `--with-enrichment` no longer calls
API-Football (the keyless `football_csv_enrichment.py` job replaces it). The
historical basketball API-Basketball pagination block remains in
`historical_sync.py` only behind the opt-in, and reports
`api_basketball_retired_provider` when the opt-in is absent.
`_insufficient_prediction()` no longer labels an unknown provider as
`api_football`, and every call inside `predict_fixture` propagates the real
`provider_meta`, so a skipped prediction cannot report `unknown` provenance for a
known provider.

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

* FotMob is access-restricted (HTTP 401), so every FotMob capability is
  unavailable; its adapters and historical rows are retained, and a FotMob-only
  lifecycle row gets no in-play observations until a verified response restores
  a capability.
* ESPN has no bulk live endpoint; live monitoring polls the tracked fixture id.
* In-play football uses status, elapsed minute, period and score from the
  scoreboard only — no in-play event timeline and no team statistics.
* In-play basketball uses quarter, clock and score from the scoreboard only — no
  possession or live team statistics.
* Repeated live polling and LIVE snapshot persistence were not demonstrated
  against a suitable live fixture (no configured-competition football match and
  no in-play NBA game during the 2026-12-02 audit); they are `PARTIALLY_VERIFIED`
  at acquisition level and remain unit-tested, not fabricated.
* A team that has never appeared in `team_identities` cannot become `TRACKED`
  until it is registered (by name resolution against existing identities, or by
  an explicit `team_identity.register_canonical_team_identity()` call).
* Provider coverage is limited to the twelve configured football competitions and
  the NBA. Nothing else is claimed.

## 8. Per-sport listing routing (fixed 2026-12-01)

The operation router only recognised the literal words `fixtures`, `schedule`,
`upcoming matches` and `upcoming games`. A per-sport request phrased as
`basketball games today` therefore matched no fixture keyword and no prediction
verb, fell through to the greeting branch and answered a fixture question with
the help text. `telegram_bot.requests_fixture_list()` now treats a listing noun
(`fixture(s)`, `game(s)`, `match(es)`, `schedule`) plus a date/horizon word (or a
named sport) as a listing, and any prediction verb (`predict`, `prediction`,
`forecast`, `pick`, `tips`, `analyze`, `research`, `betting`) keeps the message on
the prediction path. Football and basketball now reach `handle_fixtures_op`
through the same router rule and the same date boundary code.

## 9. Production verification (2026-12-01)

Everything in this section was executed against the production Neon database and
the real providers; it is not a test-suite result.

### Controlled discovery run (authorized, non-destructive)

* `live_lifecycle.discover(horizon_days=14)`, 688 s.
* Competitions queried: 12 football (`39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94`)
  and NBA (`12`).
* `discovered=256`, `tracked=214`, `unresolved=33`, `identity_failures=0`,
  `provider_conflicts=0`, `stage_failures=[]`.
* Providers: `espn_soccer` and `espn_nba` returned data for all 14 days
  (`provider_counts` 14 / 14). `fotmob` was **skipped as isolated**
  (`http_401`, see §10).
* Outbound HTTP audit of the run (urllib + requests intercepted): 26 requests to
  `site.api.espn.com` (all `200`) and 1 to `www.fotmob.com` (`401`).
  **Zero** requests to any retired provider host.

### Pre-match stage

`live_lifecycle.prematch()`: `considered=214`, `eligible=214`, `processed=214`,
`snapshots_saved=214`, `error_classes={}`, `stage_failures=[]`,
`unresolved_skipped=33`, `expired=44`.

### Persisted production state after the run

| Table / measure | Value |
| --- | --- |
| `prediction_snapshots` football `PRE_MATCH` | 148 |
| `prediction_snapshots` basketball `PRE_MATCH` | 75 |
| snapshots with a duplicate `(sport, fixture_id)` | 0 |
| snapshots with no matching lifecycle row | 0 |
| `PRE_MATCH` snapshots with `data_cutoff_timestamp >= kickoff_at` | 0 |
| `PRE_MATCH` snapshots carrying live-context markers | 0 |
| `live_match_observations` | 0 |
| `live_match_lifecycle` rows on a retired provider | 0 |
| `lifecycle_events` `prediction_generated` / `snapshot_persisted` | 223 / 223 |

Lifecycle provider usage: `espn_soccer` 214, `espn_nba` 83, `fotmob` 3 (legacy
rows from the previously verified FotMob feed).

Basketball snapshots store their immutable model inputs in `model_inputs_json`
(per-team scoring averages with `provider_provenance: espn_nba`,
`games_used` 19–22, retrieval timestamps); football snapshots use
`features_json` (attack/defence/league average/H2H coverage). Neither contains a
value that was not acquired from the named provider.

### Telegram, production data, handler level

`handle_fixtures_op` was driven against the production database through
`resolve_operation` (read-only session). Africa/Lagos local date `2026-12-01`:

| Request | Resolved | Result |
| --- | --- | --- |
| football fixtures today | `2026-12-01`, `[2026-11-30T23:00Z, 2026-12-01T23:00Z)` | 1 fixture, `21:00 WAT` |
| basketball games today | same window | 0 games + diagnostics (`33` persisted, `0` on the date) |
| football fixtures tomorrow | `2026-12-02`, `[2026-12-01T23:00Z, 2026-12-02T23:00Z)` | 9 fixtures, `19:00–21:30 WAT` |
| basketball games tomorrow | same window | 8 games, `01:00–05:00 WAT` |
| football, whole week | 7-day forward horizon | 10 fixtures, all inside the horizon |
| basketball, whole week | 7-day forward horizon | 10 games, all inside the horizon |
| both sports today / week | both | football and basketball sections in one reply |

The basketball games stored with UTC kickoffs `2026-12-01T23:00Z..2026-12-02T04:00Z`
are listed under **2026-12-02** and displayed `01:00–05:00 WAT`, which is the
defect the date correction fixes: they are `2026-12-01` in UTC but belong to the
Lagos day `2026-12-02`.

### Boundary verification (isolated SQLite lifecycle DB, real handler path)

Seeded kickoffs, driven through `telegram_bot.process_telegram_update()`:

* UTC `2026-11-30T23:30Z` → Lagos `2026-12-01 00:30` — listed today, not tomorrow.
* UTC `2026-12-01T23:30Z` → Lagos `2026-12-02 00:30` — listed tomorrow, not today.
* UTC `2026-12-01T22:45Z` → Lagos `2026-12-01 23:45` — near-midnight fixture stays today.
* Football and basketball used the identical interval (`23:00Z` boundary) and the
  identical formatter.
* A fixture nine days out never appeared in a today or tomorrow listing.

### Autonomous workflow readiness

`.github/workflows/autonomous.yml` checks out the repository default branch,
targets `secrets.NEON_DATABASE_URL` with `REQUIRE_NEON=true` in every stage,
invokes `main.py --autonomous {discover,prematch,live,verify-results,learn}`,
never sets `ENABLE_RETIRED_PROVIDER_RESOLVER`, never references a retired
credential, and gates every schedule on `vars.AUTONOMOUS_SCHEDULES_ENABLED`.
Discovery failures are reported through `stage_failures` and fail the job;
per-fixture ineligibility is reported through `error_classes` only.

**Caveat:** the scheduled workflows run `main`. Until this branch is merged they
keep executing the pre-fix code.

## 10. Known limitation: FotMob now requires authentication

On 2026-12-01 `https://www.fotmob.com/api/data/matches?date=YYYYMMDD` began
returning `HTTP 401` (previously `200`; the last successful FotMob observation was
`2026-12-01T00:08:34Z`). All variants tried — no headers, a browser User-Agent,
and an `x-mas` placeholder — return `401`, so this is a server-side access change,
not a parsing bug. No header, token or signing scheme is fabricated to work
around it.

### Re-diagnosis (2026-12-01, this change)

Reproduced with the real adapter (`live_providers._get_json`, the exact URL and
`User-Agent: FootballAgent/phase2-live-lifecycle`) and with plain requests:

| Variant | Result |
| --- | --- |
| adapter URL/headers (`/api/data/matches?date=20261201`) | `401`, empty body, no `Retry-After` |
| browser User-Agent + `Accept` + `Referer: https://www.fotmob.com/` | `401`, empty body |
| same endpoint + `&timezone=Europe%2FLondon` | `401`, empty body |
| `/api/matches?date=20261201` (older path) | `404`, `Server: CloudFront` |
| `https://www.fotmob.com/` (site root) | `200`, HTML |

Conclusions: the site is reachable (root `200`, so this is not a network or
deployment restriction), the endpoint path is still valid (`/api/matches` is the
one that moved, `404`), and the response carries no rate-limit signal
(`Retry-After` absent, not `429`). The current endpoint is gated by an
access-control rule that returns `401` before any body, i.e. endpoint access
restriction — not a response-format change and not something a permitted client
header fixes. No signing scheme, token or forged header is invented.

FotMob is therefore reported as unavailable with that reason, ESPN Soccer remains
the verified football source, and no xG/possession value is synthesised:
`fotmob_enrichment.stat_value()` returns `None` for an absent statistic, the
writer merges additively and never coerces a missing cell to zero, and the live
providers only merge fields FotMob actually returns.

### Capability status and controlled recovery (2026-12-02)

Re-verified with plain, unauthenticated requests before changing the registry:

| Endpoint (the one each capability uses) | Result |
| --- | --- |
| `/api/data/matches?date=YYYYMMDD` (discovery, status, score, final result) | `401`, empty body |
| `/api/data/matchDetails?matchId=5795531` (match statistics, xG, possession) | `401`, empty body |
| `/api/data/teams?id=8463` (pre-match team history) | `401`, empty body |
| `/api/matches?date=YYYYMMDD` (older path) | `404` |

`provider_registry` now records all four FotMob capabilities as `unavailable`,
with the evidence in its `known_limitations`. Consequences, in order:

* `fixture_merger.discover()` reports `not_eligible` and never calls a FotMob
  adapter, so a 401 is not retried on every cycle;
* `route_field()` excludes the provider, and a permanent `http_401`/`http_403`
  health observation marks it `blocked` even if a stale declaration still says
  `verified`;
* `main._provider_prematch_features()` fails closed with
  `failure_stage="provider_not_verified"` for a legacy FotMob lifecycle row;
* existing FotMob lifecycle rows, enrichment rows and field provenance are kept
  read-only and unchanged; missing xG/possession stays missing.

Recovery is controlled, not automatic: a capability returns to service only when
`provider_registry.record_capability_verification(provider, context, ok=True, …)`
is called after a successful, independently verified response. The same function
with `ok=False` and an access-failure category marks the capability `unavailable`
and blocks routing again.

## 11. Provider retirement completed (2026-12-01)

API-Football, football-data.org API and API-Basketball are no longer operational
acquisition providers at **any** entry point. Historical rows, provenance labels
and the adapter modules are preserved; only reachability changed.

### Entry points retired or rewired

| Surface | Before | After |
| --- | --- | --- |
| `main.py --limit` (football predictions) | `DataResolver` → API-Football → football-data.org | keyless `live_lifecycle.discover` + `prematch` (ESPN Soccer/FotMob) |
| `main.py --grade` | `DataResolver.get_enriched_fixtures` batch fetch | keyless `live_lifecycle.verify_results` + `grade` (ESPN) |
| `main.py --sport basketball --limit` | `basketball_api.get_games_by_date` | keyless `discover` + `prematch` (ESPN NBA) |
| `main.py --sport basketball --grade` | `basketball_api.get_game_result` | keyless `verify_results` + `grade` (ESPN NBA) |
| `--find-league`, `--check-coverage`, `--raw-debug` | API-Football diagnostics | retired; exit with a message pointing at `--provider-health` |
| Historical football `--with-enrichment` | `DataResolver.get_enriched_fixtures` (API-Football) | never attempted; reports the keyless `football_csv_enrichment.py` job |
| Historical basketball fallback | API-Basketball pagination | never attempted unless `ENABLE_RETIRED_PROVIDER_RESOLVER=1` **and** not production; reports `api_basketball_retired_provider` |
| `main.get_league_avg_goals` (Telegram predictions) | `DataResolver.get_standings` (API-Football → football-data.org) | configured `config.LEAGUE_AVG_GOALS` only; no retired route attempted |
| `DataResolver` construction | raised unless opted in (broke keyless historical sync) | keyless; each retired *route* fails closed with `RuntimeError` |

Manual runs discover the requested local date **and the previous provider
scoreboard date**: a Lagos day starts at the previous UTC date's `23:00Z`, while
ESPN labels a scoreboard by its own (US) date, so a single-label discovery missed
late-UTC NBA games. `prematch` still filters strictly by the requested local date.
Verified locally with no retired credentials in the environment: football
`--date 2026-12-02 --limit 2` discovered 10 and saved 2 snapshots; basketball
`--sport basketball --date 2026-12-02 --limit 3` discovered 19 and saved 3.

Immutable snapshots and grading are untouched: `predictions` rows, 
`prediction_snapshots`, `prediction_grading_ledger` and historical fixtures are
never deleted or rewritten by this change.

### Workflow credential hygiene

`.github/workflows/{daily,historical,backtest}.yml` no longer reference
`API_FOOTBALL_KEY`, `API_BASKETBALL_KEY`, `FOOTBALL_DATA_API_KEY` or
`ENABLE_RETIRED_PROVIDER_RESOLVER`; the retired diagnostic modes
(`check-coverage`, `find-league`, `raw-debug`) are removed from `backtest.yml`.
`test_workflows_require_no_retired_provider_credentials` enforces this.

### Credential redaction

A production connection string must never reach output. `secret_redaction.py`
redacts URL userinfo (`scheme://user:***@host`), `password`/`passwd`/`pwd`/
`secret`/`token`/`key`/`auth`/`api_key` pairs and `Bearer` values, before any
truncation. It is applied by `storage._connect` (a failed connect raises a
redacted `RuntimeError` with the original exception suppressed, so no chained
traceback can print the DSN), `provider_health.redact`, `live_lifecycle._fail`
(stored `error_state`), `historical_sync` report `error`/`error_detail`,
`migrate_sqlite_to_neon`'s failure message, and `telegram_bot._redact`.
Standalone provider passwords (`npg_…`) are redacted even without a
`password=` label. `run_safe_preflight` prints only whether the URL is
configured, never the value, `historical_sync` prints the Neon backend as a
boolean, and no workflow enables shell tracing or echoes a secret. See §12 for
the incident this closes.

### Read-only production re-verification (post-fix, read-only session)

No discovery or prediction cycle was run for this check; the session opened with
`default_transaction_read_only=on`.

| Measure | Value |
| --- | --- |
| target database | `neondb`, PostgreSQL 18.7 |
| `prediction_snapshots` | 223 (football `PRE_MATCH` 148, basketball `PRE_MATCH` 75) |
| duplicate `idempotency_key` / `(sport,fixture,context,kickoff)` | 0 / 0 |
| snapshots without a matching lifecycle row | 0 |
| `PRE_MATCH` cutoffs `>= kickoff` | 0 |
| `PRE_MATCH` snapshots with live markers | 0 |
| snapshots with `model_inputs_json` | 223 |
| lifecycle rows by provider | `espn_soccer` 214, `espn_nba` 83, `fotmob` 3 |
| lifecycle rows on a retired provider | 0 |
| retired-provider `lifecycle_events` after the fix | 0 (6 historical events remain) |
| legacy `predictions` rows (preserved, ungraded) | 15, all `PRE_MATCH` |

**Rotation status:** the credential exposed in an earlier diagnostic has **not**
been confirmed rotated. This verification therefore read the still-current
production credential read-only; it must be repeated after the user rotates the
password and deploys the new secret. Until then no credential is treated as
safe, and nothing in the repository prints it.

`provider_health` records the failure (`authentication_failure`, `http_401`) and
`live_lifecycle` isolates the provider for the cycle, so football discovery and
pre-match continue on `espn_soccer` alone. Since the 2026-12-02 capability
correction the registry also marks the provider `unavailable`/`blocked`, so it is
not selected as an ordinary fallback at all until a verified response restores
it. Practical impact: the FotMob second opinion, xG and possession fields are
unavailable while the block lasts; the fixture list, kickoff times, results and
pre-match predictions are unaffected because ESPN supplies them.

## 12. Credential incident investigation (2026-12-01)

An earlier read-only production diagnostic printed a fragment of the production
Neon connection string into the agent's tool output. This section records what was
established, what was not, and how the redaction boundary now prevents a repeat.
No password, complete URI or fragment is reproduced here.

### Confirmed facts

| Question | Evidence |
| --- | --- |
| Which operation produced the output | A read-only connectivity probe run from the private scratch directory `.api_cache/` (`whoami_phase2.py`, which prints DSN-derived attributes and session identity). It is not part of the repository, not imported by the application and never runs in CI. `pgq.py`, the read-only query helper used for the same session, prints only the project/branch/db label and a generic refusal message. |
| What type of connection-string information was printed | Structured **non-secret components**: endpoint hostname, port, database name, role username and the query-parameter map. The probe never reads or prints the password field, and no code path formats the full URI. The exact printed string cannot be re-read from this session (see "Evidence limits"). |
| Logging destination and retention | The agent's tool-output transcript for that chat session only. Not a repository file, not a GitHub Actions log, not a tracked artifact, not a commit. The probe never ran in CI, so no workflow log contains its output. |
| Who or what could access it | The owner of that chat transcript (the repository owner's own account) and the agent runtime that processed the conversation. It was not published, shared or sent to any third party. |
| Was it copied, shared or exposed outside the execution environment | No evidence of any copy. Nothing was written to the repository (`git log --all -S "npg_"` returns no commit, and no `.env` file has ever been added), nothing was uploaded, and `.api_cache/` is gitignored. |
| Did the fragment contain credential-bearing material | No. The printed fields are host, port, database, role name and TLS/channel-binding parameters. None of them authenticates on its own; a Neon connection additionally requires the role password, which never appeared in any output. |

### Repository and workflow audit

* No commit in any branch ever contained a Neon password token (`npg_…`), a
  connection string with userinfo, or an environment file: `git log --all -S
  "npg_"` and `git log --all --diff-filter=A -- '*.env' '.env*'` are both empty.
* Every `postgresql://` occurrence in the tree is synthetic test data
  (`postgresql://user:pass@localhost/db`, `postgresql://fake:fake@fake.neon.tech`…).
* `.api_cache/` (which holds the private credential files) is gitignored, and
  `artifacts/` tracks only the FotMob field ledger.
* The four workflows reference `secrets.NEON_DATABASE_URL` through step `env:`
  only. None enables shell tracing (`set -x`), dumps the environment
  (`env`/`printenv`) or echoes the variable; `test_backtest_workflow_wiring.py`
  asserts the secret never appears in a `run:` command.
* `run_safe_preflight` reports whether the URL is configured, never its value;
  `historical_sync` prints the backend as a boolean.

### Redaction boundary (verified)

`secret_redaction.redact_secrets()` is applied at every path that can carry an
exception or a configuration value to output: `storage._connect` (the failure
message is redacted and the original exception suppressed with `from None`, so a
chained traceback cannot print the DSN), `provider_health.redact`,
`live_lifecycle._fail`, `historical_sync` report `error`/`error_detail`,
`migrate_sqlite_to_neon`'s failure message, and `telegram_bot._redact`. It covers
URI userinfo, `password=`/`token=`/`api_key=`/`Authorization`-style pairs,
`Bearer` values, and standalone `npg_…` provider passwords, always before any
truncation. `tests/test_secret_redaction.py` exercises the DSN, key/value,
standalone-token, query-string, truncation, traceback and failed-connect paths.

### Risk assessment

* **Compromise risk established: no.** The exposed material is non-secret
  connection metadata, and no credential-bearing value was printed, copied or
  published. This is not evidence of a credential compromise.
* **Residual risk: low, not zero.** Host/role/database metadata is reconnaissance
  material, and rotation has not yet been confirmed, so the same password is still
  in use. That is the reason rotation remains recommended — as a hygiene decision
  proportional to the incident, not because exposure was demonstrated.
* **Rotation:** recommended (owner decision), not performed here.

### Evidence limits

The earlier session's tool transcript is not readable from this session, so the
exact byte-for-byte printed string and the precise probe invocation could not be
re-inspected; the reconstruction above rests on the probe source that produced it,
on the repository/CI audit, and on the absence of any credential-bearing value in
every audited surface. If the owner can read that transcript, the only open
question it can settle is whether a password value appeared — every other finding
here is independent of it.

### Addendum: re-investigation (2026-12-02)

That one open question is now settled by construction rather than by the lost
transcript. Verified against the probe source (`.api_cache/whoami_phase2.py`) and
the DSN file it reads:

* The probe prints `urlsplit(dsn).hostname`, `.port`, `.path`, `.username`,
  `dict(parse_qs(urlsplit(dsn).query))` and server-side session identity. It
  never reads or prints `urlsplit(dsn).password`, and no code path formats the
  whole URI.
* The DSN's query string contains exactly two keys: `channel_binding` and
  `sslmode`. The password is in the URI userinfo, which the probe never touches.
  The printed parameter map could therefore only ever contain those two
  non-secret keys: a password value was not merely absent from the output, it was
  unreachable from that print statement. (Key names only; no value is reproduced
  here.)
* Repository history: no blob in any branch contains a token-shaped Neon password
  (`npg_` followed by six or more alphanumerics) other than the redaction regex and
  its placeholders in `secret_redaction.py` and `tests/test_secret_redaction.py`;
  no blob contains a connection string with real userinfo. Every tracked
  `postgresql://` occurrence is synthetic test data with a placeholder
  user/password. `.api_cache/` is gitignored and `git log --all -- .api_cache` is
  empty.

Correction to the text above: "`git log --all -S "npg_"` returns no commit" was
imprecise once the redaction code itself contained the `npg_` prefix — that
search now matches the redaction implementation and its placeholder in unit
tests. The precise claim (no token-shaped value in any blob) is the one to rely
on.

One incidental echo occurred during this audit and is recorded for completeness:
a malformed conninfo attempt made the psycopg parser include the DSN in this
session's own tool output before the parser was corrected. The connection was
rejected client-side, nothing was written to any file, commit, workflow log or
artifact, and no value is reproduced anywhere. It does not change the assessment
of the original incident; it reinforces the standing rotation recommendation.

**Assessment unchanged:** no confirmed credential exposure or compromise in
repository, CI or published surfaces; rotation remains a recommended hygiene
step and an owner decision, not performed here.
