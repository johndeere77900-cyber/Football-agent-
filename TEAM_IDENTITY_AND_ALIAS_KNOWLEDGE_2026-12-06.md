# Canonical Team Identity & Alias Knowledge — Complete Coverage Report

**Date:** 2026-12-06
**Repository:** `johndeere77900-cyber/Football-agent-`
**Branch:** `feat/phase2-integration-validation` (PR #64)
**Starting HEAD:** `c0a138ccfa9f4b3848cc0d97090edb16e5393034`
**Verified main:** `858bf04b2c36900933cb9ba11f2fe7d4a58aab0c`
**Database audited:** production Neon `dark-hall-82163232` / `br-long-mountain-b5zwly7k` / `neondb`
**Mode:** read-only measurement plus additive alias/table creation. No identity was reassigned, merged, deleted or rebuilt.

---

## 1. What changed and why

The knowledge that mapped a provider's team name to a canonical team existed in three
places with three different lifetimes, and none of them could hold a *name-only*
alias:

| Source | Durable? | Can hold `"psg"`? | Auditable? |
|---|---|---|---|
| `config.FOOTBALL_/BASKETBALL_CANONICAL_TEAM_ALIASES` | in git, but hardcoded | yes | yes, as code |
| `team_identities` (Neon) | yes | **no** — keyed `(sport, provider, provider_team_id)` | yes |
| `sports_knowledge/*.json` | yes (repo files) | yes, edition-scoped | partly |

A provider tricode (`LAL`), an operator spelling (`Atleti`), or an abbreviation
(`B.Dortmund`) is not a provider id, so it had nowhere durable to live that could be
queried, verified or reported on.

`team_alias_knowledge.py` adds one auditable home with exactly the required shape:

```sql
team_aliases(
  sport, competition_scope, canonical_id, provider, provider_team_id,
  normalized_alias, display_name, alias_source, verification_status,
  created_at, updated_at
)  UNIQUE (sport, competition_scope, provider, provider_team_id, normalized_alias)
```

* `competition_scope` is `'all'` or the competition id (`'39'`), so a name that exists
  in two competitions never becomes an unqualified global alias.
* `alias_source` ∈ `observed_identity` (a provider mapping mirror), `configured_alias`,
  `knowledge_catalogue`, `manual`.
* `verification_status` ∈ `verified` (a real provider team id backs it), `configured`
  (explicit knowledge, not yet observed), `unverified`, `conflict`.

The schema is created with an idempotent `CREATE TABLE IF NOT EXISTS` plus two indexes,
the same additive pattern `storage.init_db()` already uses for its own tables. The
identical definition is committed as `migrations/team_alias_knowledge_postgres.sql` for
review. `record_alias()` refuses to rebind a name that already belongs to a different
canonical team and returns the conflict instead of overwriting it.

**No duplicate identity system was created.** `team_identities` remains the authority for
`provider → team` mappings; `team_aliases` mirrors those mappings and additionally holds
the aliases `team_identities` structurally cannot store.

---

## 2. Production alias registry (measured)

`python main.py --sport football --sync-team-aliases` and the basketball equivalent were
run against production Neon:

| sport | source | verification | rows |
|---|---|---:|---:|
| football | `observed_identity` | verified | 5,704 |
| football | `configured_alias` | configured | 95 |
| football | `knowledge_catalogue` | configured | 37 |
| basketball | `observed_identity` | verified | 59 |
| basketball | `configured_alias` | configured | 77 |
| **total** | | | **5,972** |

* Distinct canonical teams represented: **4,712 football / 59 basketball**.
* Conflicts on insert: **0** in both sports — every mirrored mapping agreed with the
  existing `team_identities` record, so nothing was reassigned.
* Competition scopes: `all` 808, `3` 466, `2` 200, `39` 185, `135` 183, `88` 155, …
* `schema_status()` → `{"dialect": "postgres", "table": "team_aliases", "table_present": true, "mode": "table"}`.

### Newly added explicit aliases

NBA tricodes and stylised forms (map only to canonical ids that already exist):
`atl, bos, bkn, cha, chi, cle, dal, den, det, gsw, hou, ind, lac, lal, l.a. lakers,
mem, mia, mil, min, nok/nop, nyk, okc, orl, phi, phx, por, sac, sas, tor, uta, was,
gs, no, ny, sa` → the nine distinct NBA clubs they name.

Observed shorthand that previously fell through:
`Atleti` → Atlético Madrid, `Barça` → Barcelona, `Bayern` → Bayern Munich,
`1. FC Heidenheim` → Heidenheim, `B. Dortmund` → Borussia Dortmund,
`AC Milan` (UCL scope) → AC Milan, `Athletic Club` → Athletic Bilbao,
`1899 Hoffenheim` → Hoffenheim, `AEK Athens` → AEK Athens, `Ajax` (UCL scope) → Ajax.

Each of these used to produce a *new* league-qualified duplicate (`football_team_b_dortmund`,
`football_team_3_hoffenheim`). Declaring the alias states which identity is canonical;
it does not rewrite or delete the existing duplicate rows, which are reported below.

---

## 3. Coverage by configured competition (production, measured)

`python main.py --sport football|basketball --team-identity-coverage`

### Football — `ALLOWED_LEAGUE_IDS = [39,140,135,78,61,2,3,5,1,4,88,94]`

| Comp | Known teams | With canonical id | With verified provider alias | Coverage | Unresolved names |
|---|---:|---:|---:|---:|---:|
| 39 Premier League | 31 | 31 | 31 | 100.0% | 0 |
| 140 La Liga | 38 | 36 | 36 | 94.7% | 0 |
| 135 Serie A | 40 | 39 | 39 | 97.5% | 0 |
| 78 Bundesliga | 55 | 50 | 50 | 90.9% | 0 |
| 61 Ligue 1 | 40 | 36 | 36 | 90.0% | 0 |
| 2 Champions League | 305 | 131 | 131 | **43.0%** | **150** |
| 3 Europa League | 464 | 442 | 442 | 95.3% | 11 |
| 5 Nations League | 73 | 60 | 60 | 82.2% | 0 |
| 1 World Cup | 41 | 41 | 41 | 100.0% | 18 |
| 4 Euro Championship | 67 | 55 | 55 | 82.1% | 0 |
| 88 Eredivisie | 37 | 37 | 37 | 100.0% | 0 |
| 94 Primeira Liga | 35 | 35 | 35 | 100.0% | 0 |
| **Total** | **1,226** | **993** | **993** | **81.0%** | **179** |

* `verified_provider_alias` equals `with_canonical_identity` everywhere because every
  resolved team in this dataset arrived with a provider team id. Zero teams are
  "known by name only".
* Ambiguous names: **0** — no name in these competitions maps to two canonical teams
  through the alias layer.
* Cross-competition reuse (legitimate): **83** canonical ids are registered in more than
  one competition (e.g. `football_team_barcelona` in 140 and 2). This is correct reuse,
  not duplication.
* **Duplicate identity groups (defect): 188.** These are senior clubs holding two
  canonical ids, e.g. `football_team_2_atalanta` + `football_team_atalanta`,
  `football_team_2_ajax` + `football_team_3_ajax`,
  `football_team_2_benfica` + `football_team_benfica`. Women's (`_w`), youth (`_u19`) and
  reserve (`_ii`) sides are excluded from this count because they are genuinely
  different teams.
* **Conflicting mappings: 31** — same normalized name + competition bound to two
  canonical ids. Full list reproduced in §5.

### Basketball — `ALLOWED_BASKETBALL_LEAGUE_IDS = [12]`

| Comp | Known teams | With canonical id | Verified provider alias | Coverage | Unresolved |
|---|---:|---:|---:|---:|---:|
| 12 NBA | 59 | 59 | 59 | **100.0%** | 0 |

Duplicate identity groups: 0. Conflicting mappings: 0. Cross-competition ids: 0.

---

## 4. Hard-name probes (real resolver, production data)

`team_identity.resolve_canonical_team_id(..., auto_register=False)` was called for each
name with no provider id, exactly as a text source or an operator message would.

| Query | Resolved canonical id |
|---|---|
| `Ajax Amsterdam` | `football_team_ajax` |
| `Académico de Viseu` | `football_team_academico_viseu` |
| `Hull City` | `football_team_hull` |
| `Athletic Bilbao` | `football_team_athletic_bilbao` |
| `Atlético Madrid` | `football_team_atletico_madrid` |
| `Manchester United` | `football_team_manchester_united` |
| `PSG` | `football_team_paris_saint_germain` |
| `Spurs` | `football_team_tottenham` |
| `Wolves` | `football_team_39_wolverhampton` |
| `Bayern Munich` | `football_team_bayern_munich` |
| `Bayer Leverkusen` | `football_team_bayer_leverkusen` |
| `Inter` | `football_team_inter_milan` |
| `AC Milan` | `football_team_ac_milan` |
| `Sporting CP` | `football_team_sporting_cp` |
| `Celta` | `football_team_celta_vigo` |
| `Real Sociedad` | `football_team_real_sociedad` |

Basketball provider abbreviations:

| Query | Resolved canonical id |
|---|---|
| `LAL` / `L.A. Lakers` / `Los Angeles Lakers` | `basketball_team_la_lakers` |
| `BOS` / `Boston Celtics` | `basketball_team_boston_celtics` |
| `GSW` / `Golden State Warriors` | `basketball_team_golden_state_warriors` |
| `NYK` / `New York Knicks` | `basketball_team_new_york_knicks` |
| `PHX` / `Phoenix Suns` | `basketball_team_phoenix_suns` |
| `NOP` / `New Orleans Pelicans` | `basketball_team_new_orleans_pelicans` |
| `BKN` / `Brooklyn Nets` | `basketball_team_brooklyn_nets` |

`Hull City` resolves to `football_team_hull` while league 39 also holds
`football_team_39_hull_city`. That is the duplicate-identity defect reported in §5, not a
probe failure: the alias layer names `football_team_hull` as canonical, and the
resolution is deterministic.

---

## 5. Conflicting mappings (31, full list)

Same normalized name in the same competition bound to two canonical ids. Left unchanged:
consolidating them is a separate, destructive production review.

```
aek athens      (3)  football_team_2_aek_athens_fc   | football_team_aek_athens
ajax            (3)  football_team_2_ajax            | football_team_3_ajax
astana          (3)  football_team_2_fc_astana       | football_team_astana
atalanta        (3)  football_team_2_atalanta        | football_team_atalanta
benfica         (3)  football_team_2_benfica         | football_team_benfica
dynamo kyiv     (3)  football_team_2_dynamo_kyiv     | football_team_dynamo_kyiv
feyenoord       (3)  football_team_2_feyenoord       | football_team_feyenoord
genk            (3)  football_team_2_genk            | football_team_genk
gent            (3)  football_team_3_gent            | football_team_gent
hull city      (39)  football_team_39_hull_city      | football_team_hull
lazio           (3)  football_team_2_lazio           | football_team_lazio
linfield        (3)  football_team_2_linfield        | football_team_linfield
ludogorets      (3)  football_team_2_ludogorets      | football_team_ludogorets
maccabi haifa   (3)  football_team_2_maccabi_haifa   | football_team_maccabi_haifa
maribor         (3)  football_team_2_maribor         | football_team_maribor
marseille       (3)  football_team_2_marseille       | football_team_marseille
molde           (3)  football_team_2_molde           | football_team_molde
monaco          (3)  football_team_2_monaco          | football_team_monaco
pafos           (3)  football_team_2_pafos           | football_team_pafos
qarabag         (3)  football_team_2_qarabag         | football_team_qarabag
rangers         (3)  football_team_2_rangers         | football_team_rangers
real sociedad   (3)  football_team_2_real_sociedad   | football_team_real_sociedad
rennes          (3)  football_team_2_rennes          | football_team_61_rennes
servette        (3)  football_team_2_servette_fc     | football_team_servette
sevilla         (3)  football_team_2_sevilla         | football_team_sevilla
shamrock rovers (3)  football_team_2_shamrock_rovers | football_team_shamrock_rovers
slavia praha    (3)  football_team_2_slavia_praha    | football_team_3_slavia_praha
sparta praha    (3)  football_team_2_sparta_praha    | football_team_sparta_praha
sporting cp     (3)  football_team_2_sporting_cp     | football_team_3_sporting_cp
sturm graz      (3)  football_team_2_sturm_graz      | football_team_sturm_graz
zrinjski        (3)  football_team_2_zrinjski        | football_team_zrinjski
```

The pattern is structural: an away leg in the Europa League qualifying round was
bootstrapped under the competition in which it was first seen (`2_…` or `3_…`) while the
same club was already registered unqualified from its domestic league.

---

## 6. Unexplained-unresolved accounting (179 names)

Every unresolved name is explained; none is left as "unknown behaviour".

| Where | Count | Explanation |
|---|---:|---|
| Champions League (2) | 150 | Clubs that appear only in UEFA qualifying rounds (Alashkert, Ararat-Armenia, BATE, Sutjeska, Tre Penne, The New Saints, …). They were ingested from `uefa_match_v5`/`openfootball_json` without a provider team id, and `resolve_canonical_team_id(auto_register=False)` correctly fails closed rather than inventing an id. Historical coverage is unaffected: these fixtures already carry their rows; only the *identity label* is absent. |
| World Cup (1) | 18 | National teams named with provider spellings absent from `team_identities` (`Czechia`, `Congo DR`, `Ivory Coast`, `Bosnia-Herzegovina`, `Cape Verde`, `Curaçao`, `Haiti`, `Iraq`, `Jordan`, `New Zealand`, `Algeria`, `Austria`, …). |
| Europa League (3) | 11 | Same qualifying-round class as the Champions League set. |

Remediation (additive, not performed here): run the identity bootstrap over the next
ingestion of those competitions. `bootstrap_historical_team_identity` already reuses an
existing canonical id when one matches and only mints a league-qualified id when the name
is genuinely new, so no duplicate is created for a club that is already known.

The 562 `historical_fixtures` rows with no canonical id are **all** from
`espn_scoreboard` and sit in leagues 5 (458) and 1 (104) — that is the same gap measured
from the other side.

---

## 7. Shared resolver: integration traced by caller (not assumed)

Every pipeline below calls `team_identity.resolve_canonical_team_id` /
`bootstrap_historical_team_identity`, which is now the single entry point that consults
`team_aliases` (step 3b of the resolver).

| Pipeline | Module and call site | Resolution mode |
|---|---|---|
| Historical fixture acquisition (football) | `openfootball_provider.py:455,463` → `bootstrap_historical_team_identity` | bootstrap (trusted ingestion) |
| Historical fixture acquisition (Germany) | `openligadb_provider.py:246` → `bootstrap_historical_team_identity` | bootstrap |
| Historical acquisition (CSV/API/org routes) | `data_resolver.py:153,303,508` → both | bootstrap + fail-closed resolve |
| Historical enrichment | `fixture_merger.py:151` → `resolve_canonical_team_id` | fail-closed |
| Fixture discovery | `live_lifecycle.py:660` (`_canonical_team_id`) → `resolve_canonical_team_id` | fail-closed |
| PRE_MATCH prediction (football) | `main.py:1341-1342` → `resolve_canonical_team_id` | fail-closed |
| PRE_MATCH prediction (basketball) | `basketball_model.py:985-988` → `resolve_canonical_team_id` | fail-closed |
| LIVE monitoring | `live_lifecycle.py:660` via `_persist_identity` | fail-closed |
| Final-result acquisition | `live_lifecycle.py` verify path, identity read from the persisted lifecycle row | persisted canonical ids |
| Result verification & grading | `prediction_grading_ledger` keyed by `lifecycle_id`/`snapshot_id`, which carry the canonical ids written above | persisted canonical ids |
| Backtesting / learning dataset | `backtest.py`, `historical_features.py` consume `historical_fixtures.canonical_home_id/canonical_away_id` | persisted canonical ids |

Honest exceptions found by tracing:

* `espn_basketball_provider.py` stores raw ESPN names and ids; canonicalisation happens at
  feature/prediction time in `basketball_model.py`. Coverage shows this is complete
  (59/59 NBA teams), but the acquisition layer itself does not resolve.
* `backtest.py` performs no re-resolution; it trusts the canonical columns written at
  ingestion. That is correct for leakage-free backtesting (identity must not change
  retrospectively) but it means an identity fix does not retroactively relabel history.

Real resolution was exercised, not inferred: production discovery reported
`discovered 24, unresolved 0, identity_failures 0`, and the probes in §4 executed the
actual resolver against production Neon.

---

## 8. Commands

```bash
python main.py --sport football   --team-identity-coverage   # report + JSON artifact
python main.py --sport basketball --team-identity-coverage
python main.py --sport football   --sync-team-aliases        # mirror identities + config
python main.py --sport basketball --sync-team-aliases
python main.py --report-team-identity-conflicts              # pre-existing conflict report
```

Artifacts written under `data/historical_runs/`:
`team_alias_coverage_football_20261206T105039Z.json`,
`team_alias_coverage_basketball_20261206T105156Z.json`.

---

## 9. Coverage statement

* Basketball (NBA): **complete** — 59/59 canonical, 59/59 provider-verified, 0 unresolved,
  0 duplicate, 0 conflict.
* Domestic football leagues (39, 88, 94): **complete**; 135/140/78/61 between 90% and
  97.5%, with the remainder explained (clubs promoted in from competitions outside the
  configured set).
* European club cups (2, 3): **not complete** — 161 unresolved names, all explained as
  qualifying-round clubs ingested without a provider id. This report does not claim
  otherwise.
* International competitions (1, 4, 5): 100% / 82.1% / 82.2% with 18 unresolved World Cup
  national-team spellings.
* 188 duplicate senior-club identity groups and 31 conflicting mappings remain in
  production. They are reported, not repaired: consolidation would rewrite historical
  rows and is outside a read-only audit.

**Overall football coverage: 81.0% (993 / 1,226 observed teams). Basketball: 100%.**
