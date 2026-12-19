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

## 6. Authenticated dataset export manifest (December 2026 hardening)

Finding 1 fixed: `historical_dataset_pipeline.py` now produces an
`export_manifest` for every export. The manifest is a deterministic canonical
JSON binding of the complete records checksum, excluded-record checksum,
identity-snapshot checksum, candidate-artifacts checksum, dataset fingerprint,
content checksum, schema version, sport, export timestamp, export identity
(`export_id`), record counts, selection, and source database metadata
(project, branch, database, role, endpoint and server metadata). The manifest
identifies a signing `key_id` and carries an HMAC-SHA256 signature computed with
Python's standard-library `hmac` and `hashlib` over the canonical unsigned
manifest. No custom cryptographic algorithm is used.

Trust keys are configured outside the exported JSON and outside the repository:

- `FOOTBALL_DATASET_MANIFEST_KEY` and `FOOTBALL_DATASET_MANIFEST_KEY_ID`:
  signing secret and key identifier used by `build_dataset_export()` and the
export CLI. Both are required; the secret must be at least 32 UTF-8 bytes.
- `FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS`: optional JSON object mapping
  `key_id` to secret for verification and rotation. When absent, verification
  trusts the single `FOOTBALL_DATASET_MANIFEST_KEY` / `KEY_ID` pair. Values are
  always read from the process environment or secret store; the export itself
  is never trusted to supply a key, public key or trust decision.

Key setup, storage and rotation:

1. Generate a high-entropy secret (at least 32 random bytes, encoded as text)
   in the deployment secret store or operator environment. Never commit it, log
   it, write it into an export JSON file, or place it in a workflow file.
2. Export with the active `KEY` / `KEY_ID`. Import, quality reports and the
   comparator verify with the trusted key set. Production signing and verification
   environments should receive only the keys they need.
3. To rotate, add the new `key_id` and secret to
   `FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS` while keeping the old entry, switch
   signing to the new key pair, and produce a new export. After old exports are
   retired, remove the old entry. Verification rejects unknown `key_id` values.
4. Missing keys, malformed key configuration, short keys, missing manifest
   fields, export-id mismatches, binding mismatches and invalid signatures all
   fail closed with `DatasetValidationError`.

Verification occurs twice: during authenticated local dataset verification
(`validate_dataset()`, `verify_dataset_file()`, `build_quality_report()`,
`comparator_rows()`) and
again at the comparator trust boundary (`baseline_reconstruction.py`). The comparator requires a `VerifiedDatasetRows` envelope produced by the adapter,
re-verifies the manifest signature with external trusted keys, regenerates the
exact comparator rows from the authenticated source payload, and rejects any
supplied row that differs from that authenticated representation. It also checks
sport, row count and the source manifest, and rejects raw/legacy rows by default.
Row-local markers such as `_dataset_event_key` and `_requires_availability` are
not proof of pipeline provenance; stripped markers cannot turn pipeline rows
into accepted legacy input.

The export enforces read-only access itself: it sets the session read-only,
opens a transaction, sets and verifies `transaction_read_only=on` and
`default_transaction_read_only=on`, then refuses the export if the role holds a
write privilege on any relation, schema or sequence in any non-system schema, a
write-capable role attribute, any direct or nested role membership or ownership
of a non-system object, or database-level `TEMP` privilege on the exported
database. Role membership is followed recursively, so a privilege inherited
through a nested membership is detected. `TEMP` is checked with
`has_database_privilege`, so a direct grant, an inherited grant and a grant to
`PUBLIC` are all detected; PostgreSQL grants `TEMP` to `PUBLIC` by default, so
the read-only role owner must revoke it on the exported database. The required
tables are matched by schema-qualified identity
(`public.historical_fixtures`, `public.historical_basketball_games`,
`public.team_identities`, `public.model_artifacts`). The exporter never commits
and always rolls back, including when read-only setup, the privilege check, the
identity check or any SELECT fails. Rollback failure fails closed: a completed
export is refused when its rollback fails, and a failed export keeps its original
exception, with the rollback failure attached as a note.

The two test-only allowances are explicit, disabled by default, and distinct:
`test_only_allow_unverified_dataset` permits a signed but UNVERIFIED synthetic
export through the comparator, and `test_only_allow_legacy_rows` permits raw
synthetic legacy rows only where existing baseline unit tests require them.
Neither allowance bypasses manifest signature verification, and partial or
malformed pipeline metadata is rejected even when the legacy allowance is used.
Synthetic tests configure a test-only key through the same environment
variables; there is no production bypass flag.

Limitations:

- HMAC is symmetric: anyone who can read the signing secret can create valid
  manifests. Protection of the secret, key separation and rotation discipline
  are therefore part of the trust boundary. The trusted key ring is not a
  verification-only credential: each trusted entry is also a signing key, so
  protecting a verification secret is equivalent to protecting signing
  authority. Asymmetric signatures are a possible future enhancement only and
  are not implemented; the crypto scheme is unchanged.
- The manifest authenticates export integrity and the exporter's declared
  source metadata only when the trusted export process and key are sound. It
  does not prove that the underlying database rows are correct, that the
  historical dataset is complete, or that the reconstructed baseline equals the
  artifact historically deployed as v3.0.0.
- The comparator's in-process re-verification assumes the Python process and its
  environment are trusted; it does not defend against arbitrary code execution
  inside that process.
- No production export, comparison, training, activation, promotion or database
  write is performed by this work. All verification tests use synthetic data and
  isolated temporary SQLite storage.
