# Historical v3.0.0 equivalence evidence (December 5–6 production window)

This note records what the reconstructed baseline in `baseline_reconstruction.py`
can and cannot claim about the production predictions on 2026-12-05 and
2026-12-06. It is offline evidence only. No production database was read or
written for this task.

**Baseline label:** `CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY`

The harness reconstructs the legacy prediction paths from the current repository
code and configuration. It is not proof that the historical deployment ran this
exact code, data, or configuration.

## 1. Directly supported by historical repository documents

Sources: `GO_LIVE_MATCHDAY_2026-12-05.md`,
`PHASE2_INTEGRATION_VALIDATION_2026-12-05.md`,
`PRODUCTION_INTEGRATION_SUPPLEMENT_2026-12-06.md`,
`PRODUCTION_DATA_INTEGRITY_AUDIT_2026-12-06.md`,
`AUTONOMOUS_NOTIFICATIONS_AND_SELF_EVALUATION_2026-12-06.md`,
`PART2_MODEL_VALIDATION_2026-12.md`, `POST_MERGE_VALIDATION_2026-12.md`.

- Production main on 2026-12-05 included commit `858bf04`; PR #64 was merged on
  2026-12-06 as `758f686`.
- Production prediction snapshots recorded `model_version = v3.0.0`,
  `feature_version = v3.0.0`, and `calibration_version = v3.0.0`. The
  calibration version was a static configuration label, not evidence of a
  fitted calibrator.
- `model_artifacts` held only `candidate` rows (0 active). `active_model.load_active`
  returned `None` for both sports, so production ran the legacy football feature
  pipeline and the basketball average-plus-constant path.
- `model_calibration_versions` had 0 promoted rows. The documents record
  `calibration_status = UNAVAILABLE` and `calibration_method = NONE` for
  production predictions. Calibration candidates trained on 2026-12-06 were
  rejected for insufficient samples.
- Documented model configuration:
  - Football: multiplicative Poisson, Elo blend weight `0.15`, recent form
    matches `8`, head-to-head matches `6`, minimum historical sample `5`,
    league average goals from historical features.
  - Basketball: `expected_home = (home_for + away_against) / 2 + 3.0`,
    `expected_away = (home_against + away_for) / 2`, `MARGIN_STD_DEV = 12.0`,
    `TOTAL_LINE = 224.5`.
- Snapshot 226 (2026-12-05, football) gives one concrete production probability
  example under `v3.0.0`: home 0.4888, draw 0.2784, away 0.2328.

## 2. Inferred from current repository code

- In `git diff 858bf04..HEAD`, the football legacy path files
  `prediction_engine.py`, `historical_features.py`, `historical_elo.py`,
  `historical_h2h.py`, and `backtest.py` have no changes. `calibration.py` also
  has no changes. The reconstructed arithmetic for those modules is therefore
  the same source code as the documented production window.
- `basketball_model.py` changed after 2026-12-05 only by adding the explicit
  `model_artifact` sentinel, explicit `total_line`, and model-source metadata
  for replay. The legacy arithmetic used by the harness (`model_artifact=None`,
  `calibrator=None`, explicit stats overrides) is unchanged.
- `config.py` model constants
  (`MODEL_VERSION`, `FEATURE_VERSION`, `CALIBRATION_VERSION`,
  `MIN_HISTORICAL_SAMPLE`, `RECENT_FORM_MATCHES`, `HEAD_TO_HEAD_MATCHES`,
  `ELO_BLEND_WEIGHT`, `BASKETBALL_HOME_ADVANTAGE_POINTS`,
  `MIN_EVALUATION_SAMPLE_THRESHOLD`) are unchanged since 2026-12-05. Changes to
  `config.py` added identity aliases and snapshot-freshness settings.
- `model_training.build_dataset()` includes only completed rows whose kickoff is
  strictly before the training cutoff (`kickoff >= cutoff` is rejected). The
  harness applies the same rule to evaluation events: an event before the
  candidate artifact's `training_cutoff` is excluded from candidate scoring,
  incumbent scoring, and paired statistics. An event exactly at the cutoff is
  permitted because the training dataset excludes it. This rule is verified in
  tests against `build_dataset()` itself for both sports.

## 3. Cannot be verified as historically identical

- The exact historical input rows and features behind snapshots 226–228 and the
  other 2026-12-05/06 snapshots were not recoverable from the repository without
  production database access.
- Whether the deployed runtime exactly matched `858bf04`/`758f686`, and whether
  any unrecorded environment, data or configuration override existed.
- Whether current `historical_features` / `historical_elo` / `historical_h2h`
  code produces identical numbers to the 2026-12-05 run on the same fixtures:
  the source files are unchanged, but the underlying data and identity aliases
  changed after 2026-12-05.
- Exact calibrated probabilities: no fitted calibrator was documented as active,
  but no historical raw-versus-served comparison was available.
- Basketball production's exact stored-history reconstruction inputs per game
  were not available; the harness uses the current authoritative point-in-time
  helper.

## 4. Known differences between current code and the historical window

- `active_model.py` changed after 2026-12-05: current code requires at least
  `config.MIN_HISTORICAL_SAMPLE` (5) team matches and a verified football
  regulation target provenance. On 2026-12-05 the adapter required only more
  than zero team matches and did not have the target-provenance check.
  Production had no active artifact in either version, so the incumbent
  legacy path was not affected. Candidate eligibility in the harness uses the
  stricter current production adapter contract.
- The harness requires explicit football competition eligibility metadata
  (`competitions[league_id]["eligible"] is True`). The production adapter treats
  an absent competition entry as unknown and allows it. The harness is
  deliberately stricter and fails closed on missing metadata.
- `main.py` now attaches historical simulation ledger context to market
  selection. The prediction probabilities are unchanged.
- The harness runs current branch HEAD code, not a checkout of `858bf04`, and
  therefore cannot claim exact historical reproduction.

## 5. What remains unchanged

The harness is offline and read-only. It does not read or write the production
database, does not activate, promote, retrain or mutate any model or calibrator,
does not establish a baseline, and does not change production thresholds,
provider architecture, or promotion gates.
