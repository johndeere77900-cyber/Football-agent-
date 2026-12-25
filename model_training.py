"""Reproducible underlying-model training, out-of-time evaluation and promotion.

The existing ``calibration`` module fits and evaluates probability *calibrators*.
That is not model retraining: it never changes an expected-goals rate, an attack
or defence strength, a pace estimate or a home advantage. This module is the
missing layer. It trains the parameters the prediction models actually consume,
freezes the training dataset, evaluates a candidate against the incumbent on
untouched future matches, and promotes only when every gate passes.

Design rules enforced here:

* **Point-in-time.** A training run takes an explicit ``cutoff``; every row at or
  after it is excluded from fitting and from the frozen dataset fingerprint.
* **Chronological split.** Fitting uses the earliest 70% of completed rows, model
  selection the next 15%, and the untouched holdout the final 15%. A candidate is
  never evaluated on data used to fit it.
* **No silent overwrite.** Artefacts are versioned rows in ``model_artifacts``;
  training writes ``candidate`` versions and promotion flips ``status`` only.
* **Honest gating.** Promotion requires a minimum evaluation sample, no material
  log-loss regression, and no per-competition regression hidden by the average.
* **Honest reporting.** If the evidence is too small, the run reports
  ``insufficient_evidence`` and nothing is promoted. No accuracy is invented.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import calibration
import config
import fixture_identity
import team_identity
import historical_target_policy
import model_activation
import poisson_model
import storage
import time_utils


def _normalise_result_label(value: Optional[str], sport: str) -> Optional[str]:
    if value is None:
        return None
    text = str(value).lower()
    mapping = {
        "home_win": "home",
        "away_win": "away",
        "draw": "draw",
        "home": "home",
        "away": "away",
    }
    label = mapping.get(text)
    if label is None:
        return None
    if sport != FOOTBALL and label == "draw":
        return None
    return label

FOOTBALL = "football"
BASKETBALL = "basketball"
SUPPORTED_SPORTS = (FOOTBALL, BASKETBALL)

# Bumped whenever a rule changes what a version's parameters mean, so a retrain
# with new rules never collides with (and silently reuses) an older artefact.
TRAINING_RULES_VERSION = "r4"
EVALUATION_PROTOCOL_VERSION = "calendar-expanding-window-v2"

# Evidence identities. Each names one estimator/policy so a stored artifact can
# prove what produced its numbers, and the verifier can reject a stale claim.
BASKETBALL_UNCERTAINTY_ESTIMATOR_VERSION = "basketball-oof-sigma-v1"
BASKETBALL_SHRINKAGE_POLICY_VERSION = "basketball-shrinkage-v1"
BASKETBALL_CALIBRATION_VERSION = "basketball-platt-oof-v1"
BASKETBALL_CALIBRATION_METHOD = "platt"
BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION = "basketball-oof-sigma-v1"
BASKETBALL_CALIBRATION_MIN_OBSERVATIONS = 20
# Rounding tolerance for re-derived weighted evidence. Persisted values are
# rounded to 6 decimals, so an exact float compare would reject honest rows.
BASKETBALL_EVIDENCE_TOLERANCE = 1e-6

FOOTBALL_ARTIFACT_KIND = "football_poisson_strengths"
BASKETBALL_ARTIFACT_KIND = "basketball_offence_defence"

# The fitting target the live football path may load. A full-match artifact is a
# goal-market model and must never serve 1X2 probabilities.
FOOTBALL_LIVE_TARGET = "regulation"
DEFAULT_FIT_TARGET = {FOOTBALL: "regulation", BASKETBALL: "final"}


def football_target_provenance(params: Any) -> Optional[str]:
    """The declared, verified fitting target of football parameters, or None.

    Fails closed. A parameter set that does not name its target, names an
    unsupported target, or was fitted under a different target-policy or
    model-eligibility policy version is unverified. Its age, version string or
    the absence of a target is never used to infer one.
    """
    if not isinstance(params, dict):
        return None
    if params.get("kind") != FOOTBALL_ARTIFACT_KIND:
        return None
    target = params.get("training_target")
    if not isinstance(target, str) or target not in historical_target_policy.FIT_TARGETS:
        return None
    if params.get("target_policy_version") != historical_target_policy.TARGET_POLICY_VERSION:
        return None
    if (
        params.get("model_eligibility_policy_version")
        != fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
    ):
        return None
    return target


def basketball_params_verified(params: Any) -> bool:
    """Whether basketball params carry the current eligibility-policy version.

    Fails closed on a missing, stale, malformed or unknown version. Shared by
    the artifact verification and production prediction paths so both agree.
    """
    if not isinstance(params, dict):
        return False
    if params.get("kind") != BASKETBALL_ARTIFACT_KIND:
        return False
    return (
        params.get("model_eligibility_policy_version")
        == fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
    )


def _utc_instant_or_none(value: Any) -> Optional[_dt.datetime]:
    """Parse a UTC-normalizable instant, or return None.

    A date-only value is a calendar date and is read as UTC midnight, which is
    how basketball history stores its kickoff. A datetime with a time component
    but no offset is ambiguous and is refused rather than guessed.
    """
    return time_utils.parse_kickoff_utc(value)


def _basketball_instant(row: Dict[str, Any]) -> _dt.datetime:
    """The UTC instant a basketball row's kickoff denotes, or a hard failure.

    Training must never fall back to comparing raw strings: two ISO-8601 strings
    with different offsets can name the same instant. A value that cannot be
    normalised is refused explicitly instead of being ordered by its text.
    """
    raw = (
        row.get("kickoff_utc")
        or row.get("kickoff")
        or row.get("kickoff_at")
        or row.get("game_date")
    )
    instant = time_utils.parse_kickoff_utc(raw)
    if instant is None:
        raise TrainingError(f"unparseable basketball kickoff timestamp: {raw!r}")
    return instant


def _basketball_kickoff_groups(
    rows: Iterable[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Tuple[_dt.datetime, List[Dict[str, Any]]]]]:
    """Order basketball rows by UTC instant and group equal instants.

    Returns the chronologically ordered rows plus one ``(instant, rows)`` group
    per distinct instant. Every consumer therefore uses the same ordering and
    the same same-instant grouping, so a fixture can never be split from a
    simultaneous one by a different timestamp spelling.
    """
    grouped: Dict[_dt.datetime, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(_basketball_instant(row), []).append(row)
    instants = sorted(grouped)
    for instant in instants:
        grouped[instant].sort(key=lambda r: str(r.get("fixture_key") or r.get("fixture_id") or ""))
    ordered = [row for instant in instants for row in grouped[instant]]
    return ordered, [(instant, grouped[instant]) for instant in instants]


def _same_instant_boundary(rows: Sequence[Dict[str, Any]], target: int) -> int:
    """Move a row-index cut forward so an equal-instant group is never split."""
    instants = [_basketball_instant(row) for row in rows]
    n = len(instants)
    cut = max(0, min(target, n))
    while 0 < cut < n and instants[cut] == instants[cut - 1]:
        cut += 1
    return cut


def _evidence_close(left: Any, right: Any) -> bool:
    """Whether two persisted numeric evidence values agree within tolerance."""
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        return False
    left_value, right_value = float(left), float(right)
    if not math.isfinite(left_value) or not math.isfinite(right_value):
        return False
    return abs(left_value - right_value) <= BASKETBALL_EVIDENCE_TOLERANCE * max(
        1.0, abs(left_value), abs(right_value)
    )


_MISSING = object()


_CALIBRATION_COUNTER_FIELDS = frozenset(
    {"calibration_observations", "calibration_fold_count"}
)


def _basketball_calibration_field_present(*args: Any, field: Any = None, **kwargs: Any) -> bool:
    """Field-aware, type-aware presence check for one calibration field.

    Boolean ``False`` is never treated as numeric zero. Numeric zero counts as
    absent only for the two legitimate counter fields
    (``calibration_observations`` and ``calibration_fold_count``); in every
    other field it is a malformed declared value. ``None``, empty string and
    empty dict remain absent everywhere.
    """
    # Resolve (field, value) from flexible calling conventions.
    resolved_field = field
    if resolved_field is None:
        resolved_field = kwargs.get("field_name") or kwargs.get("name")
    value = kwargs.get("value", _MISSING)
    positional = list(args)
    if positional and isinstance(positional[0], str) and resolved_field is None:
        resolved_field = positional[0]
        positional = positional[1:]
    if value is _MISSING:
        if positional:
            value = positional[0]
            positional = positional[1:]
        else:
            value = None
    if positional and resolved_field is None and isinstance(positional[0], str):
        resolved_field = positional[0]

    if isinstance(value, bool):
        return True
    if value is None:
        return False
    if isinstance(value, str):
        return value != ""
    if isinstance(value, dict):
        return value != {}
    if isinstance(value, (int, float)):
        if resolved_field in _CALIBRATION_COUNTER_FIELDS:
            return value != 0
        return True
    return True


# Public aliases for the shared field-aware calibration-field rule.
basketball_calibration_field_present = _basketball_calibration_field_present
calibration_field_present = _basketball_calibration_field_present


def _basketball_calibration_field_empty(*args: Any, **kwargs: Any) -> bool:
    return not _basketball_calibration_field_present(*args, **kwargs)


basketball_calibration_field_empty = _basketball_calibration_field_empty
calibration_field_empty = _basketball_calibration_field_empty


def basketball_calibration(params: Any) -> Dict[str, Any]:
    """Resolve the basketball moneyline calibrator declared by stored params.

    Returns a status record. ``UNCALIBRATED`` is a supported, honest state when
    no calibration evidence is declared at all. A *declared* calibration is
    either fully verifiable or refused by raising ``TrainingError`` with a
    reason code; it is never silently dropped. Programming errors are not caught
    here, so a defect can never masquerade as an uncalibrated artifact.
    """
    if not isinstance(params, dict) or params.get("kind") != BASKETBALL_ARTIFACT_KIND:
        raise TrainingError("UNSUPPORTED_ARTIFACT_KIND")
    fields = (
        "calibration_version",
        "calibration_method",
        "calibration_parameters",
        "calibration_observations",
        "calibration_fold_count",
        "calibration_source_policy_version",
        "calibration_cutoff",
        "calibration_last_fold_cutoff",
        "calibration_protocol_version",
        "calibration_dataset_fingerprint",
    )
    declared = any(
        _basketball_calibration_field_present(field, params.get(field)) for field in fields
    )
    if not declared:
        return {
            "status": "UNCALIBRATED",
            "version": None,
            "method": None,
            "parameters": None,
            "observations": 0,
            "fold_count": 0,
            "cutoff": None,
            "last_fold_cutoff": None,
            "source_policy_version": None,
        }
    if params.get("calibration_version") != BASKETBALL_CALIBRATION_VERSION:
        raise TrainingError("MISSING_OR_STALE_CALIBRATION_VERSION")
    if params.get("calibration_method") != BASKETBALL_CALIBRATION_METHOD:
        raise TrainingError("MISSING_CALIBRATION_EVIDENCE")
    parameters = params.get("calibration_parameters")
    if not isinstance(parameters, dict):
        raise TrainingError("MISSING_CALIBRATION_PARAMETERS")
    a = parameters.get("a")
    b = parameters.get("b")
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
        for v in (a, b)
    ):
        raise TrainingError("INVALID_CALIBRATION_PARAMETERS")
    observations = params.get("calibration_observations")
    if (
        isinstance(observations, bool)
        or not isinstance(observations, int)
        or observations < BASKETBALL_CALIBRATION_MIN_OBSERVATIONS
    ):
        raise TrainingError("INSUFFICIENT_CALIBRATION_EVIDENCE")
    fold_count = params.get("calibration_fold_count")
    if isinstance(fold_count, bool) or not isinstance(fold_count, int) or fold_count < 1:
        raise TrainingError("INVALID_CALIBRATION_FOLD_COUNT")
    if params.get("calibration_source_policy_version") != BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION:
        raise TrainingError("MISSING_OR_STALE_CALIBRATION_SOURCE_POLICY")
    # A calibrated artifact must declare the exact protocol that produced its
    # evidence. A missing, malformed or unsupported value is a refusal, not a
    # skipped check: otherwise an artifact could drop the field to pass.
    protocol = params.get("calibration_protocol_version")
    if not isinstance(protocol, str) or protocol != EVALUATION_PROTOCOL_VERSION:
        raise TrainingError("MISSING_OR_STALE_CALIBRATION_PROTOCOL_VERSION")
    cutoff = _utc_instant_or_none(params.get("calibration_cutoff"))
    if cutoff is None:
        raise TrainingError("INVALID_CALIBRATION_CUTOFF")
    last_cutoff = _utc_instant_or_none(params.get("calibration_last_fold_cutoff"))
    if last_cutoff is None:
        raise TrainingError("INVALID_CALIBRATION_CUTOFF")
    if last_cutoff < cutoff:
        raise TrainingError("INVALID_CALIBRATION_CUTOFF")
    return {
        "status": "CALIBRATED",
        "version": BASKETBALL_CALIBRATION_VERSION,
        "method": BASKETBALL_CALIBRATION_METHOD,
        "parameters": {"a": float(a), "b": float(b)},
        "observations": observations,
        "fold_count": fold_count,
        "cutoff": cutoff.isoformat(),
        "last_fold_cutoff": last_cutoff.isoformat(),
        "source_policy_version": BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION,
    }


def basketball_calibration_declared(params: Any) -> bool:
    """Whether ``params`` declare any basketball calibration evidence.

    Detection is deliberately independent of ``kind``: a missing, malformed or
    unsupported artifact kind must not hide a declared calibration. The same
    field set and emptiness rule as ``basketball_calibration`` is used, so the
    two stay consistent.
    """
    if not isinstance(params, dict):
        return False
    fields = (
        "calibration_version",
        "calibration_method",
        "calibration_parameters",
        "calibration_observations",
        "calibration_fold_count",
        "calibration_source_policy_version",
        "calibration_cutoff",
        "calibration_last_fold_cutoff",
        "calibration_protocol_version",
        "calibration_dataset_fingerprint",
    )
    return any(
        _basketball_calibration_field_present(field, params.get(field)) for field in fields
    )


def basketball_apply_moneyline_calibration(raw_home_win: float, calibration: Dict[str, Any]) -> float:
    """Apply a resolved Platt calibrator to a raw home-win probability."""
    probability = max(1e-6, min(1.0 - 1e-6, float(raw_home_win)))
    logit = math.log(probability / (1.0 - probability))
    parameters = calibration["parameters"]
    scaled = float(parameters["a"]) * logit + float(parameters["b"])
    calibrated = 1.0 / (1.0 + math.exp(-max(-700.0, min(700.0, scaled))))
    return max(0.0, min(1.0, calibrated))


def _basketball_shrinkage_reasons(params: Dict[str, Any]) -> List[str]:
    """Re-derive weighted ESS and shrinkage factors from persisted evidence."""
    reasons: List[str] = []
    k = params.get("shrinkage_k")
    if (
        isinstance(k, bool)
        or not isinstance(k, (int, float))
        or not math.isfinite(float(k))
        or float(k) < 0
    ):
        return ["MISSING_SHRINKAGE_EVIDENCE"]
    k = float(k)
    offence = params.get("offence")
    if not isinstance(offence, dict) or not offence:
        return ["MISSING_OFFENCE_RATINGS"]
    teams = set(offence.keys())
    blocks = {
        "EFFECTIVE_SAMPLE_SIZES": params.get("team_effective_sample_sizes"),
        "TRAINING_WEIGHT_SUMS": params.get("team_training_weight_sums"),
        "TRAINING_WEIGHT_SUMSQ": params.get("team_training_weight_sumsq"),
        "SHRINKAGE_FACTORS": params.get("team_shrinkage_factors"),
    }
    for name, block in blocks.items():
        if not isinstance(block, dict):
            reasons.append(f"MISSING_TEAM_{name}")
    if reasons:
        return reasons
    for name, block in blocks.items():
        if set(block.keys()) != teams:
            reasons.append(f"MISSING_OR_EXTRA_TEAM_{name}")
    if reasons:
        return reasons
    ess = blocks["EFFECTIVE_SAMPLE_SIZES"]
    weight_sums = blocks["TRAINING_WEIGHT_SUMS"]
    weight_sumsq = blocks["TRAINING_WEIGHT_SUMSQ"]
    factors = blocks["SHRINKAGE_FACTORS"]
    for team in sorted(teams):
        values = (ess[team], weight_sums[team], weight_sumsq[team], factors[team])
        if any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
            for v in values
        ):
            reasons.append("INVALID_TEAM_WEIGHT_EVIDENCE")
            break
        if float(weight_sums[team]) < 0 or float(weight_sumsq[team]) <= 0 or float(ess[team]) < 0:
            reasons.append("INVALID_TEAM_WEIGHT_EVIDENCE")
            break
        if not 0.0 <= float(factors[team]) <= 1.0:
            reasons.append("INVALID_SHRINKAGE_FACTOR")
            break
    if reasons:
        return reasons
    for team in sorted(teams):
        expected = _effective_sample_size(weight_sums[team], weight_sumsq[team])
        if not _evidence_close(expected, ess[team]):
            reasons.append("INCONSISTENT_EFFECTIVE_SAMPLE_SIZE")
            break
    if reasons:
        return reasons
    for team in sorted(teams):
        n_eff = float(ess[team])
        expected = n_eff / (n_eff + k) if (n_eff + k) > 0 else 0.0
        if not _evidence_close(expected, factors[team]):
            reasons.append("INCONSISTENT_SHRINKAGE_FACTOR")
            break
    return reasons


def _basketball_calibration_reasons(params: Dict[str, Any], artifact: Dict[str, Any]) -> List[str]:
    """Fail-closed calibration provenance checks for one stored artifact."""
    try:
        calibration = basketball_calibration(params)
    except TrainingError as exc:
        return [str(exc)]
    if calibration["status"] != "CALIBRATED":
        return []
    declared_fingerprint = params.get("calibration_dataset_fingerprint")
    if not isinstance(declared_fingerprint, str) or not declared_fingerprint:
        return ["MISSING_CALIBRATION_DATASET_FINGERPRINT"]
    artifact_fingerprint = artifact.get("dataset_fingerprint")
    if isinstance(artifact_fingerprint, str) and artifact_fingerprint and declared_fingerprint != artifact_fingerprint:
        return ["CALIBRATION_DATASET_FINGERPRINT_MISMATCH"]
    return []


def basketball_calibration_evidence(artifact: Any) -> Dict[str, Any]:
    """Resolve the calibration evidence declared by one basketball artifact.

    Fail-closed: a declared calibration is either fully verifiable or raises
    ``TrainingError`` with a reason code. An artifact that declares no
    calibration resolves to ``UNCALIBRATED``. A non-basketball artifact raises
    ``UNSUPPORTED_ARTIFACT_KIND``.
    """
    if not isinstance(artifact, dict):
        raise TrainingError("NO_ARTIFACT")
    params = artifact.get("params") or {}
    reasons = _basketball_calibration_reasons(params, artifact)
    if reasons:
        raise TrainingError(reasons[0])
    return basketball_calibration(params)


def artifact_verification(artifact: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Whether a stored artifact is a verified model the running code may use.

    Legacy rows stay readable for audit, but a football row that cannot prove
    which target it was fitted on is reported unverified and is refused by the
    prediction and promotion paths. Basketball artifacts require the current
    model eligibility-policy version; missing, stale, malformed or unknown
    versions are reported unverified.
    """
    if not isinstance(artifact, dict):
        return {"verified": False, "training_target": None, "reasons": ["NO_ARTIFACT"]}
    sport = artifact.get("sport")
    params = artifact.get("params") or {}
    if sport == FOOTBALL:
        target = football_target_provenance(params)
        if target is None:
            return {
                "verified": False,
                "training_target": None,
                "reasons": ["UNVERIFIED_TARGET_PROVENANCE"],
            }
        return {"verified": True, "training_target": target, "reasons": []}
    if sport == BASKETBALL:
        reasons: List[str] = []
        if params.get("kind") != BASKETBALL_ARTIFACT_KIND:
            reasons.append("UNSUPPORTED_ARTIFACT_KIND")
        elif not basketball_params_verified(params):
            reasons.append("UNVERIFIED_MODEL_ELIGIBILITY_POLICY_VERSION")
        # Additive evidence checks: only enforced for artifacts that already
        # declare at least one of the new evidence fields (new-style artifacts).
        # Legacy rows without any new field stay readable under the old rules.
        new_evidence_fields = (
            "phase_policy_version",
            "uncertainty_estimator_version",
            "shrinkage_policy_version",
            "calibration_version",
            "evaluation_protocol_version",
        )
        declares_new = any(params.get(f) is not None for f in new_evidence_fields) or (
            isinstance(params.get("metrics"), dict)
            and any(params["metrics"].get(f) is not None for f in new_evidence_fields)
        )
        if declares_new:
            required = [
                ("phase_policy_version", fixture_identity.BASKETBALL_PHASE_POLICY_VERSION),
                ("uncertainty_estimator_version", BASKETBALL_UNCERTAINTY_ESTIMATOR_VERSION),
                ("shrinkage_policy_version", BASKETBALL_SHRINKAGE_POLICY_VERSION),
            ]
            for field, expected in required:
                if params.get(field) != expected:
                    reasons.append(f"MISSING_OR_STALE_{field.upper()}")
            # uncertainty OOF evidence
            if not isinstance(params.get("uncertainty_sample_count"), int) or params.get("uncertainty_sample_count", 0) <= 0:
                reasons.append("MISSING_UNCERTAINTY_SAMPLE_COUNT")
            if params.get("uncertainty_training_cutoff") is None:
                reasons.append("MISSING_UNCERTAINTY_TRAINING_CUTOFF")
            # shrinkage + weighted ESS evidence, re-derived from persisted sums.
            reasons.extend(_basketball_shrinkage_reasons(params))
            # calibration evidence: an honestly uncalibrated artifact is allowed,
            # but a declared calibration must be fully verifiable or it is refused.
            reasons.extend(_basketball_calibration_reasons(params, artifact))
            # evaluation protocol version must match the implemented protocol.
            epv = params.get("evaluation_protocol_version")
            if epv is None:
                m = params.get("metrics") if isinstance(params.get("metrics"), dict) else {}
                epv = m.get("evaluation_protocol_version")
            if epv != EVALUATION_PROTOCOL_VERSION:
                reasons.append("MISSING_OR_STALE_EVALUATION_PROTOCOL_VERSION")
            # artifact-level cutoff + fingerprint must be present.
            artifact_cutoff = artifact.get("training_cutoff")
            artifact_fp = artifact.get("dataset_fingerprint")
            if artifact_cutoff is None:
                reasons.append("MISSING_TRAINING_CUTOFF")
            if not artifact_fp:
                reasons.append("MISSING_DATASET_FINGERPRINT")
        verified = not reasons
        return {
            "verified": verified,
            "training_target": params.get("training_target"),
            "reasons": reasons,
        }
    return {"verified": False, "training_target": None, "reasons": ["UNSUPPORTED_SPORT"]}


# A competition is only scored by the trained artefact when its teams have
# enough repeated meetings for a strength estimate to mean anything. Cup and
# international competitions (few matches per team, 400+ different teams) are
# left to the historical feature path instead of being predicted from noise.
COMPETITION_MIN_ROWS = 300
COMPETITION_MIN_MEDIAN_MATCHES = 8

# The validation sample a production status change requires. This is a policy
# constant, not a training setting: a training run may declare a smaller
# evaluation minimum for an experiment and the artefact records that value, but
# no caller and no stored metric can lower what promotion or baseline
# establishment requires. Changing this number is a reviewed policy change.
PRODUCTION_MIN_EVAL_SAMPLES = 300

# Football completion statuses; basketball uses FT/AOT. Anything else (abandoned,
# postponed, cancelled, interrupted) is excluded rather than treated as a result.
FOOTBALL_COMPLETE_STATUSES = frozenset({"FT", "AET", "PEN"})
BASKETBALL_COMPLETE_STATUSES = frozenset({"FT", "AOT"})

DEFAULT_SETTINGS: Dict[str, Any] = {
    "train_fraction": 0.70,
    "validation_fraction": 0.15,
    "half_life_days": 365.0,
    "min_train_samples": 200,
    "min_eval_samples": 300,
    "log_loss_tolerance": 0.0,
    "competition_log_loss_tolerance": 0.02,
    "iterations": 60,
    "damping": 0.5,
}

TABLE = "model_artifacts"

_SQLITE_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    version              TEXT PRIMARY KEY,
    sport                TEXT NOT NULL,
    status               TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    training_cutoff      TEXT NOT NULL,
    dataset_fingerprint  TEXT NOT NULL,
    params_json          TEXT NOT NULL,
    metrics_json         TEXT NOT NULL,
    parent_version       TEXT,
    feature_version      TEXT,
    notes                TEXT
);
CREATE INDEX IF NOT EXISTS idx_model_artifacts_sport_status
    ON {TABLE} (sport, status);
"""


class TrainingError(RuntimeError):
    """Raised when a training request cannot be honoured safely."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _settings(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    merged = dict(DEFAULT_SETTINGS)
    if overrides:
        merged.update({k: v for k, v in overrides.items() if v is not None})
    train = float(merged["train_fraction"])
    validation = float(merged["validation_fraction"])
    if not 0 < train < 1 or not 0 <= validation < 1 or train + validation >= 1:
        raise TrainingError("train/validation fractions must leave a held-out period.")
    if int(merged["min_eval_samples"]) <= 0:
        raise TrainingError("min_eval_samples must be positive.")
    return merged


# --------------------------------------------------------------------- dataset


def _kickoff(row: Dict[str, Any], sport: str) -> Optional[str]:
    raw = row.get("kickoff_at") or row.get("game_date")
    if raw is None:
        return None
    return str(raw)


def _is_complete(row: Dict[str, Any], sport: str) -> bool:
    """A row is a result only with a terminal status *and* a final score.

    A non-null score alone is not proof the match finished: abandoned, postponed
    and suspended records can carry a score while the result is unresolved. The
    status is therefore mandatory, never optional.
    """
    status = str(row.get("status_short") or "").strip().upper()
    if not status:
        return False
    if sport == FOOTBALL:
        if status not in FOOTBALL_COMPLETE_STATUSES:
            return False
        home, away = row.get("home_goals"), row.get("away_goals")
    else:
        if status not in BASKETBALL_COMPLETE_STATUSES:
            return False
        home, away = row.get("home_points"), row.get("away_points")
    if isinstance(home, bool) or isinstance(away, bool):
        return False
    try:
        int(home)
        int(away)
    except (TypeError, ValueError):
        return False
    return True


def _team_keys(row: Dict[str, Any], sport: str) -> Tuple[Optional[str], Optional[str]]:
    if sport == FOOTBALL:
        home = row.get("canonical_home_id") or row.get("home_team_id") or row.get("home_team")
        away = row.get("canonical_away_id") or row.get("away_team_id") or row.get("away_team")
    else:
        # Basketball uses verified canonical ids only, so training and inference
        # share one identity representation. A provider id or display name is
        # never a fitting key.
        home = row.get("canonical_home_id")
        away = row.get("canonical_away_id")
    return (
        str(home) if home is not None else None,
        str(away) if away is not None else None,
    )


def model_eligible_rows(
    rows: Iterable[Dict[str, Any]], sport: str
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Split rows by the shared identity-eligibility rule, with counts.

    Every fitting and predictive-evaluation entry point calls this helper, so a
    secondary path cannot quietly accept a row the primary builder rejected.
    """
    eligible: List[Dict[str, Any]] = []
    excluded = {"unresolved_identity": 0, "quarantined_identity": 0}
    for row in rows:
        status = fixture_identity.model_eligibility(row, sport)
        if status == "ELIGIBLE":
            eligible.append(row)
        elif status == "QUARANTINED":
            excluded["quarantined_identity"] += 1
        else:
            excluded["unresolved_identity"] += 1
    return eligible, excluded


def target_fingerprint(
    rows: Iterable[Dict[str, Any]], sport: str, target: str = "regulation"
) -> str:
    """Deterministic fingerprint of the rows and scores one target fit uses.

    Only model-eligible rows with an explicit score for ``target`` are hashed,
    together with each fixture's normalised competition identity, the target
    name and the target-policy, model-eligibility and identity policy versions.
    A regulation-score change therefore moves only the regulation fingerprint,
    and a full-match-score change only the full-match one. An unresolved
    identity contributes nothing.
    """
    if sport == FOOTBALL and target not in historical_target_policy.FIT_TARGETS:
        raise TrainingError(f"unsupported football fitting target: {target}")
    payload: List[Any] = []
    for row in rows:
        if not fixture_identity.is_model_eligible(row, sport):
            continue
        if sport == FOOTBALL:
            scores = historical_target_policy.fitting_scores(row, target, sport)
        else:
            try:
                scores = (int(row["home_score"]), int(row["away_score"]))
            except (KeyError, TypeError, ValueError):
                scores = None
        if scores is None:
            continue
        payload.append(
            [
                row.get("fixture_key"),
                row.get("kickoff"),
                row.get("home"),
                row.get("away"),
                # Normalised competition identity: a fixture's league/competition
                # is part of what the model was fitted on, so it must move the
                # fingerprint when it changes.
                fixture_identity.competition_of(row),
                int(scores[0]),
                int(scores[1]),
            ]
        )
    document = {
        "sport": sport,
        "target": target,
        "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
        "model_eligibility_policy_version": (
            fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
        ),
        "identity_policy_version": fixture_identity.LOGICAL_IDENTITY_POLICY_VERSION,
        "rows": payload,
    }
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def dataset_fingerprints(dataset: Dict[str, Any]) -> Dict[str, str]:
    """Every stored target fingerprint, with a legacy single-value fallback."""
    stored = dataset.get("fingerprints")
    if isinstance(stored, dict) and stored:
        return {str(k): str(v) for k, v in stored.items()}
    fallback = dataset.get("fingerprint")
    sport = str(dataset.get("sport") or FOOTBALL)
    if not fallback:
        return {}
    return {DEFAULT_FIT_TARGET.get(sport, "final"): str(fallback)}


def fingerprint_for(dataset: Dict[str, Any], target: Optional[str] = None) -> str:
    """The fingerprint for ``target``. Never borrows another target's value."""
    sport = str(dataset.get("sport") or FOOTBALL)
    resolved = target or DEFAULT_FIT_TARGET[sport]
    value = dataset_fingerprints(dataset).get(resolved)
    if not value:
        raise TrainingError(
            f"dataset has no {resolved}-target fingerprint; cannot version a {sport} model"
        )
    return value


def artifact_version(sport: str, target: str, cutoff: Any, fingerprint: str) -> str:
    """Target-aware artifact version identifier.

    The target and its own fingerprint are part of the identifier, so a
    regulation fit and a full-match fit of the same rows and cutoff can never
    share a version.
    """
    return (
        f"{sport}-{target}-{str(cutoff)[:10]}-{TRAINING_RULES_VERSION}"
        f"-{str(fingerprint)[:10]}"
    )


def build_dataset(
    sport: str,
    rows: Iterable[Dict[str, Any]],
    cutoff: str,
    raw_rows: Optional[Dict[Any, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Freeze completed rows strictly before ``cutoff`` into a versioned dataset.

    Rows are rejected (and the rejection counted) rather than repaired: a match
    without a usable kickoff, both identities and a completed score is not a
    training example.

    ``raw_rows`` optionally maps ``(source, fixture_id)`` to the stored provider
    payload. It is used only to recover the regulation score of an AET/PEN
    fixture and to check the full-match score. A missing payload leaves the
    regulation target unavailable; it is never guessed.
    """
    if sport not in SUPPORTED_SPORTS:
        raise TrainingError(f"unsupported sport: {sport}")
    cutoff_text = str(cutoff)
    cutoff_instant: Optional[_dt.datetime] = None
    if sport == BASKETBALL:
        cutoff_instant = time_utils.parse_kickoff_utc(cutoff)
        if cutoff_instant is None:
            raise TrainingError(f"unparseable basketball dataset cutoff: {cutoff!r}")
    accepted: List[Dict[str, Any]] = []
    raw_rows = raw_rows or {}
    rejected = {
        "incomplete": 0,
        "no_kickoff": 0,
        "malformed_kickoff": 0,
        "no_identity": 0,
        "no_provenance": 0,
        "at_or_after_cutoff": 0,
        "duplicate": 0,
        "duplicate_fixture": 0,
        "quarantined_identity": 0,
        "unresolved_identity": 0,
        "incomplete_target": 0,
        "contradictory_target": 0,
        "ineligible_model_identity": 0,
        "phase_missing": 0,
        "phase_excluded": 0,
        "phase_play_in": 0,
        "missing_regulation_target": 0,
        "missing_full_match_target": 0,
    }
    seen = set()
    candidate_rows: List[Dict[str, Any]] = []
    for row in rows:
        kickoff = _kickoff(row, sport)
        if not kickoff:
            rejected["no_kickoff"] += 1
            continue
        kickoff_utc: Optional[str] = None
        if sport == BASKETBALL:
            instant = time_utils.parse_kickoff_utc(kickoff)
            if instant is None:
                # Malformed or ambiguous values fail closed. Text comparison is
                # never used, so the same instant written with another offset
                # cannot land on the wrong side of the cutoff.
                rejected["malformed_kickoff"] += 1
                continue
            kickoff_utc = instant.isoformat()
            if instant >= cutoff_instant:
                rejected["at_or_after_cutoff"] += 1
                continue
        elif kickoff >= cutoff_text:
            rejected["at_or_after_cutoff"] += 1
            continue
        # Source provenance is part of the data contract: a result whose origin
        # is unknown cannot be audited later, so it is not a training example.
        if not str(row.get("source") or "").strip():
            rejected["no_provenance"] += 1
            continue
        if not _is_complete(row, sport):
            rejected["incomplete"] += 1
            continue
        home, away = _team_keys(row, sport)
        if not home or not away or home == away:
            rejected["no_identity"] += 1
            continue
        key = (
            row.get("fixture_id") or row.get("game_id"),
            row.get("source"),
            str(row.get("league_id")),
            row.get("season"),
            kickoff,
        )
        if key in seen:
            rejected["duplicate"] += 1
            continue
        seen.add(key)
        candidate_rows.append(
            {
                "fixture_id": row.get("fixture_id") or row.get("game_id"),
                "source": row.get("source"),
                "league_id": row.get("league_id"),
                "season": row.get("season"),
                "kickoff_at": kickoff,
                "kickoff_utc": kickoff_utc,
                "status_short": row.get("status_short"),
                "home_team": row.get("home_team"),
                "away_team": row.get("away_team"),
                "home_team_id": row.get("home_team_id"),
                "away_team_id": row.get("away_team_id"),
                "canonical_home_id": row.get("canonical_home_id"),
                "canonical_away_id": row.get("canonical_away_id"),
                "home_goals": row.get("home_goals"),
                "away_goals": row.get("away_goals"),
                "home_points": row.get("home_points"),
                "away_points": row.get("away_points"),
                "provider_provenance": row.get("provider_provenance"),
                "season_type": row.get("season_type"),
                "raw_sha256": None,
            }
        )

    identity = fixture_identity.deduplicate_logical_fixtures(candidate_rows, sport)
    rejected["quarantined_identity"] = identity["counts"]["quarantined"]
    rejected["unresolved_identity"] = identity["counts"]["unresolved"]
    rejected["duplicate_fixture"] += identity["counts"]["collapsed"]

    for item in identity["accepted"]:
        raw_key = (str(item.get("source") or ""), str(item.get("fixture_id")))
        raw_fixture = raw_rows.get(raw_key)
        targets = historical_target_policy.build_targets(
            item, sport=sport, raw_fixture=raw_fixture
        )
        eligibility_status = fixture_identity.model_eligibility(item, sport)
        phase = None
        if sport == BASKETBALL:
            phase = fixture_identity.basketball_phase_of(item, raw_fixture)
        # Phase eligibility: primary model allow-list only. Fail closed on
        # missing/malformed phase; play-in and excluded phases are tracked
        # separately and never enter the primary model.
        if sport == BASKETBALL:
            reason = fixture_identity.basketball_phase_reason(phase)
            if reason == "phase_missing":
                rejected["phase_missing"] += 1
                continue
            if reason == "phase_play_in_excluded_pending_evaluation":
                rejected["phase_play_in"] += 1
                continue
            if reason is not None:
                rejected["phase_excluded"] += 1
                continue
        home_score = targets.get("full_home_score")
        away_score = targets.get("full_away_score")
        if home_score is None or away_score is None:
            if targets.get("target_notes"):
                rejected["contradictory_target"] += 1
            else:
                rejected["incomplete_target"] += 1
            continue
        fixture_key = item.get("logical_fixture_key") or (
            f"{item.get('source')}|{item.get('fixture_id')}"
        )
        accepted.append(
            {
                "fixture_key": fixture_key,
                "logical_fixture_key": item.get("logical_fixture_key"),
                "identity_status": item.get("identity_status"),
                "identity_policy_version": fixture_identity.LOGICAL_IDENTITY_POLICY_VERSION,
                "league_id": item.get("league_id"),
                "season": item.get("season"),
                "kickoff": item.get("kickoff_at"),
                "kickoff_utc": item.get("kickoff_utc"),
                # A football model key is a verified canonical id only. A
                # provider id or a display name stays a display field and is
                # never a fitting key.
                "home": item.get("canonical_home_id"),
                "away": item.get("canonical_away_id"),
                "home_team": item.get("home_team"),
                "away_team": item.get("away_team"),
                "canonical_home_id": item.get("canonical_home_id"),
                "canonical_away_id": item.get("canonical_away_id"),
                "status_short": item.get("status_short"),
                "model_eligible": eligibility_status == "ELIGIBLE",
                "eligibility_reason": (
                    None if eligibility_status == "ELIGIBLE" else eligibility_status
                ),
                "phase": phase if sport == BASKETBALL else None,
                "phase_policy_version": (
                    fixture_identity.BASKETBALL_PHASE_POLICY_VERSION
                    if sport == BASKETBALL
                    else None
                ),
                "home_score": int(home_score),
                "away_score": int(away_score),
                "regulation_home_score": targets.get("regulation_home_score"),
                "regulation_away_score": targets.get("regulation_away_score"),
                "source": item.get("source"),
                "provider_fixture_id": item.get("fixture_id"),
                "source_provenance": item.get("source_provenance"),
                "season_type": item.get("season_type"),
                "source_records": item.get("source_records") or [],
                "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
                "targets": targets,
                "target_match_result": (
                    targets.get("match_result")
                    if sport == FOOTBALL
                    else targets.get("moneyline")
                ),
            }
        )
    if sport == BASKETBALL:
        accepted.sort(
            key=lambda r: (_basketball_instant(r), str(r.get("fixture_key") or ""))
        )
    else:
        accepted.sort(key=lambda r: (r["kickoff"], r["fixture_key"]))
    eligible_for_model = [row for row in accepted if row["model_eligible"]]
    rejected["ineligible_model_identity"] = len(accepted) - len(eligible_for_model)
    rejected["missing_regulation_target"] = sum(
        1
        for row in eligible_for_model
        if historical_target_policy.fitting_scores(row, "regulation", sport) is None
    )
    rejected["missing_full_match_target"] = sum(
        1
        for row in eligible_for_model
        if historical_target_policy.fitting_scores(row, "full", sport) is None
    )
    eligibility = {
        "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
        "phase_policy_version": (
            fixture_identity.BASKETBALL_PHASE_POLICY_VERSION
            if sport == BASKETBALL
            else None
        ),
        "source_rows": len(candidate_rows),
        "identity_eligible_rows": identity["counts"]["accepted"]
        - identity["counts"]["unresolved"],
        "unresolved_rows": identity["counts"]["unresolved"],
        "ambiguous_or_quarantined_rows": identity["counts"]["quarantined"],
        "model_eligible_rows": len(eligible_for_model),
        "regulation_fit_rows": len(eligible_for_model)
        - rejected["missing_regulation_target"],
        "full_match_fit_rows": len(eligible_for_model)
        - rejected["missing_full_match_target"],
        "phase_counts": {
            "phase_missing": rejected.get("phase_missing", 0),
            "phase_excluded": rejected.get("phase_excluded", 0),
            "phase_play_in": rejected.get("phase_play_in", 0),
        }
        if sport == BASKETBALL
        else None,
    }
    # One fingerprint per fitting target, over the rows and scores that model
    # actually fits. Only model-eligible rows are hashed, so adding an
    # unresolved source row cannot change the identity of the fitted model.
    fingerprints = {
        target: target_fingerprint(eligible_for_model, sport, target)
        for target in (
            historical_target_policy.FIT_TARGETS
            if sport == FOOTBALL
            else (DEFAULT_FIT_TARGET[BASKETBALL],)
        )
    }
    fingerprint = fingerprints[DEFAULT_FIT_TARGET[sport]]
    return {
        "sport": sport,
        "cutoff": cutoff_text,
        "rows": accepted,
        "row_count": len(accepted),
        "rejected": rejected,
        "identity": identity["counts"],
        "identity_policy_version": fixture_identity.LOGICAL_IDENTITY_POLICY_VERSION,
        "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
        "phase_policy_version": (
            fixture_identity.BASKETBALL_PHASE_POLICY_VERSION
            if sport == BASKETBALL
            else None
        ),
        "eligibility": eligibility,
        "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
        "fingerprint": fingerprint,
        "fingerprints": fingerprints,
    }


def chronological_split(
    dataset: Dict[str, Any], settings: Optional[Dict[str, Any]] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """Earliest rows train, middle rows select, latest rows are the holdout.

    Only identity-eligible rows take part. An unresolved row still exists in
    the dataset for provenance, but it never occupies a split position, so it
    cannot shift a chronological boundary or reach a fitted parameter.
    """
    settings = _settings(settings)
    sport = str(dataset.get("sport") or FOOTBALL)
    eligible, _excluded = model_eligible_rows(dataset["rows"], sport)
    rows = eligible
    if sport == BASKETBALL:
        # Order by the UTC instant, never by the raw string, so a differently
        # spelled-but-equal instant cannot land in the wrong period.
        rows, _groups = _basketball_kickoff_groups(rows)
    n = len(rows)
    train_end = int(n * float(settings["train_fraction"]))
    validation_end = train_end + int(n * float(settings["validation_fraction"]))
    if sport == BASKETBALL:
        # Same-instant fixtures stay together: a cut advances to the end of
        # the equal-instant group instead of separating simultaneous fixtures.
        train_end = _same_instant_boundary(rows, train_end)
        validation_end = _same_instant_boundary(rows, validation_end)
        validation_end = max(validation_end, train_end)
    return {
        "train": rows[:train_end],
        "validation": rows[train_end:validation_end],
        "holdout": rows[validation_end:],
    }


# ------------------------------------------------------------------- football


def _decay_weights(rows: Sequence[Dict[str, Any]], half_life_days: float) -> List[float]:
    if not rows:
        return []
    half_life = max(float(half_life_days), 1.0)
    latest = max(_parse_instant(r["kickoff"]) for r in rows)
    weights = []
    for row in rows:
        age_days = max((latest - _parse_instant(row["kickoff"])).total_seconds() / 86400.0, 0.0)
        weights.append(0.5 ** (age_days / half_life))
    return weights


def _parse_instant(value: str) -> _dt.datetime:
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise TrainingError(f"unparseable kickoff timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        # Dates without an offset are used consistently (relative ordering and
        # decay only), never interpreted as a UTC instant for storage.
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed


def fit_football_model(
    rows: Sequence[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
    *,
    target: str = "regulation",
) -> Dict[str, Any]:
    """Fit time-decayed attack/defence strengths and home advantage.

    Expected goals follow the multiplicative Poisson form the prediction engine
    already uses (``league_average * attack * opponent_defence``), with separate
    home and away base rates so home advantage is learned rather than assumed.
    Updates are damped geometric means, which is stable at small samples.

    ``target`` selects the training score, and the fitted parameters name it:

    * ``regulation`` (default) fits the 90-minute score, so the Poisson grid it
      produces is a regulation-time 1X2 / double-chance model.
    * ``full`` fits the full-match goals without shootout goals, for totals,
      BTTS and team goals.

    Rows without an explicit score for the requested target are excluded and
    counted. Rows without an eligible canonical identity are excluded before
    any score is read.
    """
    settings = _settings(settings)
    if target not in historical_target_policy.FIT_TARGETS:
        raise TrainingError(f"unsupported football fitting target: {target}")
    eligible, ineligible = model_eligible_rows(rows, FOOTBALL)
    fitted: List[Dict[str, Any]] = []
    missing_target = 0
    for row in eligible:
        scores = historical_target_policy.fitting_scores(row, target, FOOTBALL)
        if scores is None:
            missing_target += 1
            continue
        fitted.append({**row, "home_score": scores[0], "away_score": scores[1]})
    rows = fitted
    if not rows:
        raise TrainingError(
            f"cannot fit a football model without eligible {target}-target matches."
        )
    weights = _decay_weights(rows, float(settings["half_life_days"]))
    home_goals = [r["home_score"] for r in rows]
    away_goals = [r["away_score"] for r in rows]
    total_weight = sum(weights)
    league_home = sum(w * g for w, g in zip(weights, home_goals)) / total_weight
    league_away = sum(w * g for w, g in zip(weights, away_goals)) / total_weight
    # A zero base rate would collapse every strength; report instead of fudging.
    if league_home <= 0 or league_away <= 0:
        raise TrainingError("training set has no goals; cannot estimate a goal rate.")

    teams = sorted({r["home"] for r in rows} | {r["away"] for r in rows})
    attack = {team: 1.0 for team in teams}
    defence = {team: 1.0 for team in teams}
    damping = float(settings["damping"])

    for _ in range(int(settings["iterations"])):
        att_num = {team: 0.0 for team in teams}
        att_den = {team: 0.0 for team in teams}
        def_num = {team: 0.0 for team in teams}
        def_den = {team: 0.0 for team in teams}
        for row, weight in zip(rows, weights):
            home, away = row["home"], row["away"]
            exp_home = league_home * attack[home] * defence[away]
            exp_away = league_away * attack[away] * defence[home]
            att_num[home] += weight * row["home_score"]
            att_den[home] += weight * exp_home
            att_num[away] += weight * row["away_score"]
            att_den[away] += weight * exp_away
            def_num[away] += weight * row["home_score"]
            def_den[away] += weight * exp_home
            def_num[home] += weight * row["away_score"]
            def_den[home] += weight * exp_away
        for team in teams:
            if att_den[team] > 0:
                ratio = att_num[team] / att_den[team]
                attack[team] *= ratio ** damping
            if def_den[team] > 0:
                ratio = def_num[team] / def_den[team]
                defence[team] *= ratio ** damping
        # Identifiability: fix the geometric mean of strengths at 1 so the base
        # rates keep their meaning.
        _normalise(attack)
        _normalise(defence)

    params = {
        "kind": "football_poisson_strengths",
        "training_target": target,
        "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
        "model_eligibility_policy_version": (
            fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
        ),
        "training_rows": len(rows),
        "excluded_ineligible_identity": (
            ineligible["unresolved_identity"] + ineligible["quarantined_identity"]
        ),
        "excluded_missing_target": missing_target,
        "league_home_goals": round(league_home, 6),
        "league_away_goals": round(league_away, 6),
        "attack": {k: round(v, 6) for k, v in attack.items()},
        "defence": {k: round(v, 6) for k, v in defence.items()},
        "half_life_days": float(settings["half_life_days"]),
        "teams_seen": len(teams),
        # Per-team completed-match counts let the production path feed a real
        # sample size to the uncertainty model instead of inventing one.
        "team_matches": {team: int(sum(1 for r in rows if team in (r["home"], r["away"]))) for team in teams},
        "competitions": competition_coverage(rows),
    }
    return params


def competition_coverage(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per-competition sample profile, and whether the artefact may score it.

    Reported with every fitted football artefact so a competition with too few
    repeated meetings is visibly abstained from rather than quietly overfitted.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("league_id")), []).append(row)
    coverage: Dict[str, Dict[str, Any]] = {}
    for league, subset in grouped.items():
        counts: Dict[str, int] = {}
        for row in subset:
            counts[row["home"]] = counts.get(row["home"], 0) + 1
            counts[row["away"]] = counts.get(row["away"], 0) + 1
        values = sorted(counts.values())
        median = values[len(values) // 2] if values else 0
        coverage[league] = {
            "rows": len(subset),
            "teams": len(counts),
            "median_matches_per_team": median,
            "eligible": len(subset) >= COMPETITION_MIN_ROWS
            and median >= COMPETITION_MIN_MEDIAN_MATCHES,
        }
    return coverage


def _normalise(strengths: Dict[str, float]) -> None:
    values = [v for v in strengths.values() if v > 0]
    if not values:
        return
    geometric = math.exp(sum(math.log(v) for v in values) / len(values))
    if geometric <= 0:
        return
    for team in strengths:
        strengths[team] /= geometric


# ----------------------------------------------------------------- basketball


def _fit_basketball_core(
    rows: Sequence[Dict[str, Any]], settings: Dict[str, Any]
) -> Tuple[Dict[str, float], Dict[str, float], float, float, List[float], Dict[str, int], Dict[str, float], Dict[str, float]]:
    """Fit ratings on ``rows`` and return in-sample residuals (training-only helper).

    This is the low-level rating fit. It is used both for the final artifact and
    for the inner (out-of-fold) sigma estimate. It does NOT apply shrinkage; the
    caller decides whether to shrink.

    Returns offence, defence, league_avg, home_edge, residuals, team_matches,
    team_weight_sum and team_weight_sumsq so callers can compute the weighted
    effective sample size per team.
    """
    weights = _decay_weights(rows, float(settings["half_life_days"]))
    total_weight = sum(weights)
    league_avg = (
        sum(w * (r["home_score"] + r["away_score"]) for w, r in zip(weights, rows))
        / (2.0 * total_weight)
    )
    if league_avg <= 0:
        raise TrainingError("training set has no points; cannot estimate a scoring rate.")
    home_edge = (
        sum(w * (r["home_score"] - r["away_score"]) for w, r in zip(weights, rows))
        / total_weight
    )
    teams = sorted({r["home"] for r in rows} | {r["away"] for r in rows})
    offence = {team: 1.0 for team in teams}
    defence = {team: 1.0 for team in teams}
    damping = float(settings["damping"])
    for _ in range(int(settings["iterations"])):
        off_num = {team: 0.0 for team in teams}
        off_den = {team: 0.0 for team in teams}
        def_num = {team: 0.0 for team in teams}
        def_den = {team: 0.0 for team in teams}
        for row, weight in zip(rows, weights):
            home, away = row["home"], row["away"]
            exp_home = league_avg * offence[home] * defence[away] + home_edge / 2.0
            exp_away = league_avg * offence[away] * defence[home] - home_edge / 2.0
            exp_home = max(exp_home, 1e-6)
            exp_away = max(exp_away, 1e-6)
            off_num[home] += weight * row["home_score"]
            off_den[home] += weight * exp_home
            off_num[away] += weight * row["away_score"]
            off_den[away] += weight * exp_away
            def_num[away] += weight * row["home_score"]
            def_den[away] += weight * exp_home
            def_num[home] += weight * row["away_score"]
            def_den[home] += weight * exp_away
        for team in teams:
            if off_den[team] > 0:
                offence[team] *= (off_num[team] / off_den[team]) ** damping
            if def_den[team] > 0:
                defence[team] *= (def_num[team] / def_den[team]) ** damping
        _normalise(offence)
        _normalise(defence)
    residuals = []
    for row in rows:
        margin = _basketball_margin(offence, defence, league_avg, home_edge, row["home"], row["away"])
        residuals.append(margin - (row["home_score"] - row["away_score"]))
    team_matches = {team: int(sum(1 for r in rows if team in (r["home"], r["away"]))) for team in teams}
    team_weight_sum: Dict[str, float] = {team: 0.0 for team in teams}
    team_weight_sumsq: Dict[str, float] = {team: 0.0 for team in teams}
    for row, weight in zip(rows, weights):
        for team in (row["home"], row["away"]):
            team_weight_sum[team] = team_weight_sum.get(team, 0.0) + float(weight)
            team_weight_sumsq[team] = team_weight_sumsq.get(team, 0.0) + float(weight) * float(weight)
    return offence, defence, league_avg, home_edge, residuals, team_matches, team_weight_sum, team_weight_sumsq


def fit_basketball_model(
    rows: Sequence[Dict[str, Any]], settings: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Fit time-decayed offensive/defensive ratings, home edge and margin spread.

    The margin standard deviation is estimated from chronologically held-out
    (out-of-fold) predictions only: no residual from a fixture the model was
    trained on enters the uncertainty estimate. Ratings are shrunk toward neutral
    (1.0) by weighted effective team sample size. Inner (OOF) models use the
    same eligibility, weighting and shrinkage rules as the final model.
    """
    settings = _settings(settings)
    eligible, ineligible = model_eligible_rows(rows, BASKETBALL)
    rows = eligible
    if not rows:
        raise TrainingError("cannot fit a basketball model without completed games.")
    ordered, groups = _basketball_kickoff_groups(rows)
    # Final ratings on all rows.
    offence_raw, defence_raw, league_avg, home_edge, _in_sample_residuals, team_matches, team_weight_sum, team_weight_sumsq = (
        _fit_basketball_core(ordered, settings)
    )
    if league_avg <= 0:
        raise TrainingError("training set has no points; cannot estimate a scoring rate.")

    shrinkage_k = float(settings.get("shrinkage_k", 10.0))
    if shrinkage_k < 0:
        raise TrainingError("shrinkage_k must be non-negative.")
    # Apply shrinkage to a copy for the final model.
    offence = {k: v for k, v in offence_raw.items()}
    defence = {k: v for k, v in defence_raw.items()}
    offence, defence, n_eff_by_team, shrinkage_by_team = _shrink_basketball_ratings(
        offence, defence, team_weight_sum, team_weight_sumsq, shrinkage_k
    )

    # Out-of-fold sigma: expanding chronological windows. Each OOF prediction
    # is generated from a model trained only on fixtures with a strictly earlier
    # kickoff instant (same-instant fixtures never enter training). The same
    # eligibility, weighting and shrinkage rules are applied to every inner model.
    min_inner = max(10, int(settings.get("min_train_samples", 200)) // 4)
    min_oof = min(30, max(5, len(ordered) // 4 if ordered else 5))
    oof_residuals: List[float] = []
    oof_cutoffs: List[str] = []
    # (predicted margin, actual margin, fold boundary) so the calibration
    # population keeps its own information boundary instead of borrowing an
    # unrelated uncertainty cutoff.
    oof_predictions: List[Tuple[float, float, str]] = []
    train_rows: List[Dict[str, Any]] = []
    for instant, test_rows in groups:
        # Grouping: equal instants form one boundary. Training rows are those
        # from strictly earlier instants only, so a simultaneous fixture never
        # enters another fixture's training population.
        boundary = time_utils.format_utc_iso(instant)
        if len(train_rows) >= min_inner and test_rows:
            try:
                i_off_raw, i_def_raw, i_la, i_he, _ir, _tm, i_tws, i_twsq = _fit_basketball_core(train_rows, settings)
            except TrainingError:
                i_off_raw = None
            if i_off_raw is not None:
                i_off = {k: v for k, v in i_off_raw.items()}
                i_def = {k: v for k, v in i_def_raw.items()}
                i_off, i_def, _, _ = _shrink_basketball_ratings(i_off, i_def, i_tws, i_twsq, shrinkage_k)
                for row in test_rows:
                    home, away = row["home"], row["away"]
                    if home not in i_off or away not in i_off or home not in i_def or away not in i_def:
                        continue
                    margin = _basketball_margin(i_off, i_def, i_la, i_he, home, away)
                    actual_margin = row["home_score"] - row["away_score"]
                    oof_residuals.append(margin - actual_margin)
                    oof_predictions.append((margin, actual_margin, boundary))
                oof_cutoffs.append(boundary)
        train_rows = train_rows + list(test_rows)
    if len(oof_residuals) < min_oof:
        raise TrainingError(
            f"insufficient out-of-fold residuals for uncertainty estimation "
            f"({len(oof_residuals)} < {min_oof})."
        )
    std = math.sqrt(sum(r * r for r in oof_residuals) / len(oof_residuals))
    uncertainty_cutoff = oof_cutoffs[0] if oof_cutoffs else None
    if oof_cutoffs:
        # The earliest held-out boundary is the first OOF training cutoff.
        uncertainty_cutoff = oof_cutoffs[0]

    # Training-only calibration: fit Platt scaling on OOF moneyline predictions.
    # The calibrator is never fit on a prediction that was used to train the
    # model that produced it, because oof_predictions come from inner (OOF)
    # models only. Uncalibrated (None) is an honest, supported state.
    # Honest state first: an uncalibrated model is supported and explicit.
    calibration_version = None
    calibration_method = None
    calibration_parameters = None
    calibration_observations = 0
    calibration_fold_count = 0
    calibration_source_policy = None
    calibration_cutoff = None
    calibration_last_fold_cutoff = None

    def _phi(x: float) -> float:
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    cal_samples: List[Tuple[float, int]] = []
    cal_boundaries: List[str] = []
    for pred_margin, actual_margin, boundary in oof_predictions:
        # Ties are not a binary moneyline outcome and are excluded explicitly.
        if actual_margin == 0:
            continue
        cal_samples.append((_phi(pred_margin / max(std, 1.0)), 1 if actual_margin > 0 else 0))
        cal_boundaries.append(boundary)
    if len(cal_samples) >= BASKETBALL_CALIBRATION_MIN_OBSERVATIONS:
        positives = sum(y for _, y in cal_samples)
        if 0 < positives < len(cal_samples):
            calibrator = calibration.fit_platt_scaling(cal_samples)
            if calibrator is not None:
                calibration_version = BASKETBALL_CALIBRATION_VERSION
                calibration_method = BASKETBALL_CALIBRATION_METHOD
                calibration_parameters = {"a": float(calibrator.a), "b": float(calibrator.b)}
                calibration_observations = len(cal_samples)
                calibration_fold_count = len(set(cal_boundaries))
                calibration_source_policy = BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION
                # The information boundary of the calibration population is
                # the earliest held-out fold boundary: no calibration sample's
                # prediction was trained on a fixture at or after its boundary.
                calibration_cutoff = min(cal_boundaries)
                calibration_last_fold_cutoff = max(cal_boundaries)

    return {
        "kind": "basketball_offence_defence",
        "training_target": "final",
        "model_eligibility_policy_version": (
            fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
        ),
        "phase_policy_version": fixture_identity.BASKETBALL_PHASE_POLICY_VERSION,
        "training_rows": len(rows),
        "excluded_ineligible_identity": (
            ineligible["unresolved_identity"] + ineligible["quarantined_identity"]
        ),
        "league_average_points": round(league_avg, 6),
        "home_edge": round(home_edge, 6),
        "offence": {k: round(v, 6) for k, v in offence.items()},
        "defence": {k: round(v, 6) for k, v in defence.items()},
        "margin_std_dev": round(max(std, 1.0), 6),
        "half_life_days": float(settings["half_life_days"]),
        "teams_seen": len(offence),
        "team_matches": {team: int(team_matches.get(team, 0)) for team in offence},
        # Minimum reproducible weighted evidence: an independent verifier can
        # re-derive ESS = (sum w)^2 / sum(w^2) and the shrinkage factor.
        "team_training_weight_sums": {team: round(float(team_weight_sum.get(team, 0.0)), 6) for team in offence},
        "team_training_weight_sumsq": {team: round(float(team_weight_sumsq.get(team, 0.0)), 6) for team in offence},
        "team_effective_sample_sizes": {team: round(float(n_eff_by_team.get(team, 0.0)), 6) for team in offence},
        "team_shrinkage_factors": {team: round(float(shrinkage_by_team.get(team, 0.0)), 6) for team in offence},
        "uncertainty_estimator_version": BASKETBALL_UNCERTAINTY_ESTIMATOR_VERSION,
        "uncertainty_method": "chronological-expanding-oof",
        "uncertainty_sample_count": len(oof_residuals),
        "uncertainty_training_cutoff": uncertainty_cutoff,
        "oof_fold_count": len(oof_cutoffs),
        "shrinkage_policy_version": BASKETBALL_SHRINKAGE_POLICY_VERSION,
        "shrinkage_k": shrinkage_k,
        "evaluation_protocol_version": EVALUATION_PROTOCOL_VERSION,
        "calibration_version": calibration_version,
        "calibration_method": calibration_method,
        "calibration_cutoff": calibration_cutoff,
        "calibration_last_fold_cutoff": calibration_last_fold_cutoff,
        "calibration_observations": calibration_observations,
        "calibration_parameters": calibration_parameters,
        "calibration_fold_count": calibration_fold_count,
        "calibration_source_policy_version": calibration_source_policy,
        "calibration_protocol_version": (
            EVALUATION_PROTOCOL_VERSION if calibration_version is not None else None
        ),
        "calibration_dataset_fingerprint": None,
        "calibration_min_observations": BASKETBALL_CALIBRATION_MIN_OBSERVATIONS,
    }


def _effective_sample_size(weight_sum: float, weight_sumsq: float) -> float:
    """Weighted effective sample size: (sum w)^2 / sum(w^2)."""
    if weight_sumsq <= 0:
        return 0.0
    return (float(weight_sum) ** 2) / float(weight_sumsq)


def _shrink_basketball_ratings(
    offence: Dict[str, float],
    defence: Dict[str, float],
    team_weight_sum: Dict[str, float],
    team_weight_sumsq: Dict[str, float],
    shrinkage_k: float,
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, float]]:
    """Shrink ratings toward neutral (1.0) in log space by effective sample size.

    Returns the shrunk offence and defence plus the per-team effective sample
    size and the shrinkage factor that was actually applied, so both can be
    persisted and re-derived by an independent verifier.
    """
    n_eff_by_team: Dict[str, float] = {}
    shrinkage_by_team: Dict[str, float] = {}
    for team in list(offence.keys()):
        ws = float(team_weight_sum.get(team, 0.0))
        wq = float(team_weight_sumsq.get(team, 0.0))
        n_eff = _effective_sample_size(ws, wq)
        n_eff_by_team[team] = n_eff
        factor = n_eff / (n_eff + shrinkage_k) if (n_eff + shrinkage_k) > 0 else 0.0
        shrinkage_by_team[team] = factor
        offence[team] = math.exp(math.log(max(offence[team], 1e-12)) * factor)
        defence[team] = math.exp(math.log(max(defence[team], 1e-12)) * factor)
    _normalise(offence)
    _normalise(defence)
    return offence, defence, n_eff_by_team, shrinkage_by_team


def _basketball_baseline_oof_evidence(
    rows: Sequence[Dict[str, Any]], settings: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Training-only OOF evidence for the equal-strength basketball baseline.

    Uses the same chronological expanding-window principle as the candidate,
    but with all team strengths fixed at 1.0 (so the predicted margin is just
    the training home edge). Raises TrainingError when OOF evidence is
    insufficient. Never falls back to in-sample residuals.
    """
    if not rows:
        raise TrainingError("cannot estimate baseline uncertainty without completed games.")
    settings = _settings(settings)
    ordered, groups = _basketball_kickoff_groups(rows)
    min_inner = max(5, int(settings.get("min_train_samples", 200)) // 8)
    residuals: List[float] = []
    oof_cutoffs: List[str] = []
    train_rows: List[Dict[str, Any]] = []
    for instant, test_rows in groups:
        # The baseline uses exactly the candidate's UTC ordering and grouping.
        boundary = time_utils.format_utc_iso(instant)
        if len(train_rows) >= min_inner and test_rows:
            margins = [r["home_score"] - r["away_score"] for r in train_rows]
            home_edge = sum(margins) / len(margins) if margins else 0.0
            for r in test_rows:
                residuals.append(home_edge - (r["home_score"] - r["away_score"]))
            oof_cutoffs.append(boundary)
        train_rows = train_rows + list(test_rows)
    min_oof = min(30, max(5, len(ordered) // 4 if ordered else 5))
    if len(residuals) < min_oof:
        raise TrainingError(
            f"insufficient out-of-fold residuals for baseline uncertainty estimation "
            f"({len(residuals)} < {min_oof})."
        )
    sigma = math.sqrt(sum(r * r for r in residuals) / len(residuals))
    sigma = max(sigma, 1.0)
    uncertainty_cutoff = oof_cutoffs[0] if oof_cutoffs else None
    return {
        "sigma": round(sigma, 6),
        "uncertainty_sample_count": len(residuals),
        "uncertainty_training_cutoff": uncertainty_cutoff,
        "oof_fold_count": len(oof_cutoffs),
    }


def _basketball_baseline_oof_sigma(
    rows: Sequence[Dict[str, Any]], settings: Optional[Dict[str, Any]] = None
) -> float:
    """Backward-compatible wrapper returning the baseline OOF sigma."""
    evidence = _basketball_baseline_oof_evidence(rows, settings)
    return float(evidence["sigma"])



def _basketball_margin(offence, defence, league_avg, home_edge, home, away) -> float:
    return (
        league_avg * offence[home] * defence[away]
        + home_edge / 2.0
        - (league_avg * offence[away] * defence[home] - home_edge / 2.0)
    )


# ------------------------------------------------------------------ prediction


def predict_football(params: Dict[str, Any], home: str, away: str) -> Optional[Dict[str, float]]:
    """Regulation-time 1X2 probabilities, or None when a side is unseen.

    An unseen team is refused rather than assigned a default strength: a made-up
    strength is a fabricated prediction input. The parameter set must prove it
    was fitted on the regulation score under the current target policy; a
    legacy set with no target metadata fails closed instead of being treated as
    regulation-trained.
    """
    if football_target_provenance(params) != FOOTBALL_LIVE_TARGET:
        return None
    expected = _football_expected_goals(params, home, away)
    if expected is None:
        return None
    home_xg = expected[0]
    away_xg = expected[1]
    grid = poisson_model.build_scoreline_grid(home_xg, away_xg)
    home_win = draw = away_win = 0.0
    for h, row in enumerate(grid):
        for a, probability in enumerate(row):
            if h > a:
                home_win += probability
            elif h == a:
                draw += probability
            else:
                away_win += probability
    total = home_win + draw + away_win
    if total <= 0:
        return None
    return {
        "home_win": home_win / total,
        "draw": draw / total,
        "away_win": away_win / total,
        "expected_home_goals": home_xg,
        "expected_away_goals": away_xg,
    }


def _football_expected_goals(
    params: Dict[str, Any], home: str, away: str
) -> Optional[Tuple[float, float]]:
    """Attack/defence expected goals, or None for an unseen side."""
    attack = params.get("attack") or {}
    defence = params.get("defence") or {}
    if home not in attack or away not in attack or home not in defence or away not in defence:
        return None
    return (
        params["league_home_goals"] * attack[home] * defence[away],
        params["league_away_goals"] * attack[away] * defence[home],
    )


def predict_football_full(
    params: Dict[str, Any], home: str, away: str
) -> Optional[Dict[str, float]]:
    """Expected goals from a full-match-fitted model, for goal markets.

    Refused unless the parameters explicitly prove a full-match fit under the
    current target policy, so a goal market can never borrow the 1X2 model's
    target or a legacy artifact's missing metadata.
    """
    if football_target_provenance(params) != "full":
        return None
    expected = _football_expected_goals(params, home, away)
    if expected is None:
        return None
    return {"expected_home_goals": expected[0], "expected_away_goals": expected[1]}


def _normalize_basketball_team_key(value: Any) -> Optional[str]:
    """Canonical string key for a basketball provider team id.

    Integer and string representations of the same provider key resolve to the
    same string, so a model fitted with integer keys and serialized through
    JSON (which turns keys into strings) can still be scored. Missing, null,
    boolean and malformed identifiers never become valid keys, and a key is
    never invented.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return text
    return None


def _normalized_basketball_maps(
    params: Dict[str, Any],
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Return (offence, defence) with normalized string keys.

    Returns None when the parameters are malformed or when two distinct source
    keys collapse onto the same normalized key, so a collision is detected
    instead of silently overwriting one team's parameters. Offence and defence
    are normalized with the same rule, so both resolve against one identity set.
    """
    offence_raw = params.get("offence")
    defence_raw = params.get("defence")
    if not isinstance(offence_raw, dict) or not isinstance(defence_raw, dict):
        return None
    offence_norm: Dict[str, Any] = {}
    for raw_key, value in offence_raw.items():
        key = _normalize_basketball_team_key(raw_key)
        # A malformed key is not a recoverable condition: the whole artifact is
        # refused rather than silently dropping that team's parameters.
        if key is None:
            return None
        if key in offence_norm:
            return None
        offence_norm[key] = value
    defence_norm: Dict[str, Any] = {}
    for raw_key, value in defence_raw.items():
        key = _normalize_basketball_team_key(raw_key)
        if key is None:
            return None
        if key in defence_norm:
            return None
        defence_norm[key] = value
    return offence_norm, defence_norm


def predict_basketball(params: Dict[str, Any], home: str, away: str) -> Optional[Dict[str, float]]:
    maps = _normalized_basketball_maps(params)
    if maps is None:
        return None
    offence, defence = maps
    home_key = _normalize_basketball_team_key(home)
    away_key = _normalize_basketball_team_key(away)
    if home_key is None or away_key is None:
        return None
    if (
        home_key not in offence
        or away_key not in offence
        or home_key not in defence
        or away_key not in defence
    ):
        return None
    league_avg = float(params["league_average_points"])
    home_edge = float(params["home_edge"])
    expected_home = (
        league_avg * offence[home_key] * defence[away_key] + home_edge / 2.0
    )
    expected_away = (
        league_avg * offence[away_key] * defence[home_key] - home_edge / 2.0
    )
    margin = expected_home - expected_away
    std = max(float(params.get("margin_std_dev") or 12.0), 1e-6)
    raw_home_win = 0.5 * (1.0 + math.erf(margin / (std * math.sqrt(2))))
    # A declared calibration must be fully verifiable, otherwise inference is
    # refused instead of quietly returning an uncalibrated probability.
    try:
        calibration_status = basketball_calibration(params)
    except TrainingError:
        return None
    if calibration_status["status"] == "CALIBRATED":
        home_win = basketball_apply_moneyline_calibration(raw_home_win, calibration_status)
        applied = 1.0
    else:
        home_win = raw_home_win
        applied = 0.0
    return {
        "home_win": home_win,
        "away_win": 1.0 - home_win,
        # The raw probability stays available for auditability.
        "raw_home_win": raw_home_win,
        "raw_away_win": 1.0 - raw_home_win,
        "calibration_applied": applied,
        "expected_margin": margin,
        "expected_home_points": expected_home,
        "expected_away_points": expected_away,
        "expected_total_points": expected_home + expected_away,
    }


def scored_fixture_identities(
    params: Dict[str, Any], sport: str, rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """Exactly which fixtures a model scores, and why the others are excluded.

    The rule mirrors ``_pick_metrics`` (eligibility, then a usable prediction,
    then a usable target), so a candidate/baseline parity check compares the
    real scored populations instead of the requested row set.
    """
    scored: List[str] = []
    excluded: Dict[str, str] = {}
    for row in rows:
        key = fixture_identity_value(row)
        if key is None:
            continue
        if not fixture_identity.is_model_eligible(row, sport):
            excluded[key] = "ineligible_identity"
            continue
        prediction = predict(params, sport, row["home"], row["away"])
        if prediction is None:
            excluded[key] = "unscored_fixture"
            continue
        actual = _normalise_result_label(
            historical_target_policy.target_match_result(row, sport), sport
        )
        if actual is None:
            excluded[key] = "missing_target"
            continue
        scored.append(key)
    return {
        "scored": sorted(scored),
        "excluded": dict(sorted(excluded.items())),
        "scored_count": len(scored),
        "excluded_count": len(excluded),
    }


def fixture_identity_value(row: Dict[str, Any]) -> Optional[str]:
    """Stable identity of one fixture row for paired-population comparison."""
    if not isinstance(row, dict):
        return None
    raw = row.get("fixture_key") or row.get("logical_fixture_key")
    if raw:
        return str(raw)
    source = str(row.get("source") or "")
    fixture_id = row.get("fixture_id") or row.get("game_id")
    if fixture_id is None:
        return None
    return f"{source}|{fixture_id}"


def predict(params: Dict[str, Any], sport: str, home: str, away: str) -> Optional[Dict[str, float]]:
    if sport == FOOTBALL:
        return predict_football(params, home, away)
    if sport == BASKETBALL:
        return predict_basketball(params, home, away)
    raise TrainingError(f"unsupported sport: {sport}")


# ---------------------------------------------------------------- evaluation


def _log_loss(probabilities: Sequence[float], outcomes: Sequence[str], labels: Sequence[str]) -> float:
    total = 0.0
    for probs, actual in zip(probabilities, outcomes):
        p = _probability_of(probs, actual, labels)
        total += -math.log(min(max(p, 1e-12), 1.0))
    return total / len(outcomes)


def _probability_of(probs: Dict[str, float], outcome: str, labels: Sequence[str]) -> float:
    if len(labels) == 3:
        key = {"home": "home_win", "draw": "draw", "away": "away_win"}[outcome]
    else:
        key = "home_win" if outcome == "home" else "away_win"
    return float(probs.get(key, 1e-12))


def _brier(probabilities: Sequence[Dict[str, float]], outcomes: Sequence[str], labels: Sequence[str]) -> float:
    total = 0.0
    for probs, actual in zip(probabilities, outcomes):
        score = 0.0
        for label in labels:
            target = 1.0 if label == actual else 0.0
            score += (_probability_of(probs, label, labels) - target) ** 2
        total += score
    return total / len(outcomes)


def evaluate_model(
    params: Dict[str, Any], sport: str, rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """Score a frozen parameter set on rows it was not fitted on."""
    labels = ["home", "draw", "away"] if sport == FOOTBALL else ["home", "away"]
    probabilities: List[Dict[str, float]] = []
    outcomes: List[str] = []
    competitions: Dict[str, List[int]] = {}
    skipped = 0
    missing_targets = 0
    ineligible = 0
    for row in rows:
        if not fixture_identity.is_model_eligible(row, sport):
            ineligible += 1
            continue
        prediction = predict(params, sport, row["home"], row["away"])
        if prediction is None:
            skipped += 1
            continue
        actual = _normalise_result_label(
            historical_target_policy.target_match_result(row, sport), sport
        )
        if actual is None:
            missing_targets += 1
            continue
        probabilities.append(prediction)
        outcomes.append(actual)
        competitions.setdefault(str(row.get("league_id")), []).append(len(outcomes) - 1)

    if not probabilities:
        return {
            "samples": 0,
            "skipped_unseen_teams": skipped,
            "missing_targets": missing_targets,
            "excluded_ineligible_identity": ineligible,
            "accuracy": None,
            "log_loss": None,
            "brier": None,
            "by_competition": {},
        }

    correct = 0
    for probs, actual in zip(probabilities, outcomes):
        best = max(labels, key=lambda label: _probability_of(probs, label, labels))
        if best == actual:
            correct += 1
    by_competition = {}
    for league_id, indexes in competitions.items():
        subset_probs = [probabilities[i] for i in indexes]
        subset_outcomes = [outcomes[i] for i in indexes]
        hits = sum(
            1
            for probs, actual in zip(subset_probs, subset_outcomes)
            if max(labels, key=lambda label: _probability_of(probs, label, labels)) == actual
        )
        by_competition[league_id] = {
            "samples": len(indexes),
            "accuracy": hits / len(indexes),
            "log_loss": _log_loss(subset_probs, subset_outcomes, labels),
        }
    return {
        "samples": len(probabilities),
        "skipped_unseen_teams": skipped,
        "missing_targets": missing_targets,
        "excluded_ineligible_identity": ineligible,
        "accuracy": correct / len(probabilities),
        "log_loss": _log_loss(probabilities, outcomes, labels),
        "brier": _brier(probabilities, outcomes, labels),
        "by_competition": by_competition,
    }


def compare_candidate(
    candidate: Dict[str, Any],
    incumbent: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide whether a candidate may replace the incumbent.

    A candidate that is merely newer is never promoted. The decision names every
    gate that failed so an operator can see why the incumbent was retained.
    """
    settings = _settings(settings)
    reasons: List[str] = []
    min_samples = int(settings["min_eval_samples"])
    candidate = candidate or {}
    samples = candidate.get("samples")
    if (
        not isinstance(samples, int)
        or isinstance(samples, bool)
        or samples < min_samples
    ):
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": [
                f"evaluation sample {samples if samples is not None else 0} "
                f"< required {min_samples}"
            ],
        }
    if not _is_finite_number(candidate.get("log_loss")):
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": ["CANDIDATE_NOT_SCORED: no finite log loss"],
        }
    if float(candidate["log_loss"]) < 0.0:
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": ["CANDIDATE_NEGATIVE_LOG_LOSS: log loss cannot be negative"],
        }
    candidate_metric_reasons = _accuracy_reasons(candidate, "CANDIDATE")
    if candidate_metric_reasons:
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": candidate_metric_reasons,
        }
    # A dictionary is not evidence. Both models need usable per-competition
    # blocks before any comparison, so an empty or malformed block cannot skip
    # the competition gates.
    candidate_competition_reasons = _competition_evidence_reasons(
        candidate.get("by_competition"), "CANDIDATE", overall_samples=samples
    )
    if candidate_competition_reasons:
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": candidate_competition_reasons,
        }
    if incumbent is None:
        # A missing incumbent is not a win. Nothing has been beaten yet, so a
        # candidate cannot promote itself into production. A first model is
        # established explicitly and separately (``establish_baseline``).
        return {
            "promote": False,
            "decision": "no_incumbent",
            "reasons": [
                "no incumbent baseline for this sport; a candidate cannot be "
                "promoted without a scored comparison"
            ],
        }
    incumbent_samples = incumbent.get("samples")
    if (
        not isinstance(incumbent_samples, int)
        or isinstance(incumbent_samples, bool)
        or incumbent_samples <= 0
    ):
        return {
            "promote": False,
            "decision": "incumbent_unscored",
            "reasons": ["INCUMBENT_INVALID_SAMPLES: incumbent sample count is not a positive whole number"],
        }
    incumbent_loss = incumbent.get("log_loss")
    if not _is_finite_number(incumbent_loss):
        return {
            "promote": False,
            "decision": "incumbent_unscored",
            "reasons": ["incumbent has no comparable metric; cannot prove improvement"],
        }
    if float(incumbent_loss) < 0.0:
        return {
            "promote": False,
            "decision": "incumbent_unscored",
            "reasons": ["INCUMBENT_NEGATIVE_LOG_LOSS: incumbent log loss cannot be negative"],
        }
    incumbent_metric_reasons = _accuracy_reasons(incumbent, "INCUMBENT")
    if incumbent_metric_reasons:
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": incumbent_metric_reasons,
        }
    incumbent_competition_reasons = _competition_evidence_reasons(
        incumbent.get("by_competition"), "INCUMBENT", overall_samples=incumbent_samples
    )
    if incumbent_competition_reasons:
        return {
            "promote": False,
            "decision": "insufficient_evidence",
            "reasons": incumbent_competition_reasons,
        }
    if candidate["log_loss"] > incumbent_loss + float(settings["log_loss_tolerance"]):
        reasons.append(
            f"log loss regressed: candidate {candidate['log_loss']:.4f} > "
            f"incumbent {incumbent_loss:.4f} + tolerance {settings['log_loss_tolerance']}"
        )
    tolerance = float(settings["competition_log_loss_tolerance"])
    incumbent_by_comp = incumbent["by_competition"]
    candidate_by_comp = candidate["by_competition"]
    # Every competition either model was scored on must be present on both
    # sides. A competition that exists for one model only is missing comparison
    # evidence, which is refused rather than read as no regression.
    for league_id in sorted(
        set(candidate_by_comp) | set(incumbent_by_comp), key=str
    ):
        metrics = candidate_by_comp.get(league_id)
        reference = incumbent_by_comp.get(league_id)
        if reference is None:
            reasons.append(
                f"competition {league_id} has no incumbent comparison evidence; "
                "a missing comparison is not a pass"
            )
            continue
        if metrics is None:
            reasons.append(
                f"competition {league_id} has no candidate evidence, but the "
                "incumbent was scored there; a missing comparison is not a pass"
            )
            continue
        if metrics["samples"] < 30:
            continue
        if metrics["log_loss"] > reference["log_loss"] + tolerance:
            reasons.append(
                f"competition {league_id} regressed: {metrics['log_loss']:.4f} > "
                f"{reference['log_loss']:.4f} + {tolerance}"
            )
    if reasons:
        return {"promote": False, "decision": "retain_incumbent", "reasons": reasons}
    return {
        "promote": True,
        "decision": "candidate_better_or_equal",
        "reasons": [
            f"log loss {candidate['log_loss']:.4f} <= incumbent {incumbent_loss:.4f} "
            f"+ tolerance {settings['log_loss_tolerance']}"
        ],
    }


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        # An integer too large for a float is not a usable score, so reject it
        # instead of letting conversion crash the promotion validation.
        return False


def _accuracy_reasons(metrics: Dict[str, Any], label: str) -> List[str]:
    """Reasons an accuracy that is present is not a valid probability metric.

    Accuracy is optional, but when it is stored it must be a finite number in
    the inclusive range [0, 1]. A missing key is not an error; a present ``None``
    or non-numeric value is.
    """
    if "accuracy" not in metrics:
        return []
    value = metrics.get("accuracy")
    if not _is_finite_number(value):
        return [f"{label}_NON_FINITE_ACCURACY"]
    if float(value) < 0.0 or float(value) > 1.0:
        return [f"{label}_ACCURACY_OUT_OF_RANGE"]
    return []


def _competition_evidence_reasons(
    block: Any, label: str, *, overall_samples: Optional[int] = None
) -> List[str]:
    """Every reason a per-competition evidence block is not usable.

    A dictionary alone proves nothing: it must hold at least one competition,
    and each competition needs a positive whole-number sample that cannot
    exceed the model's overall evaluation sample, a finite non-negative log
    loss, and an accuracy in [0, 1] when one is present. ``NaN`` and both
    infinities are rejected here, before a comparison can treat them as an
    ordinary value.
    """
    if not isinstance(block, dict):
        return [f"{label}_COMPETITION_EVIDENCE_NOT_A_DICT"]
    if not block:
        return [f"{label}_COMPETITION_EVIDENCE_EMPTY"]
    reasons: List[str] = []
    for league_id, metrics in block.items():
        key = str(league_id)
        if not key.strip():
            reasons.append(f"{label}_COMPETITION_KEY_INVALID")
            continue
        if not isinstance(metrics, dict):
            reasons.append(f"{label}_COMPETITION_{key}_MALFORMED")
            continue
        samples = metrics.get("samples")
        if not isinstance(samples, int) or isinstance(samples, bool) or samples <= 0:
            reasons.append(f"{label}_COMPETITION_{key}_INVALID_SAMPLES")
        elif overall_samples is not None and samples > overall_samples:
            reasons.append(
                f"{label}_COMPETITION_{key}_SAMPLES_EXCEED_OVERALL"
            )
        loss = metrics.get("log_loss")
        if not _is_finite_number(loss):
            reasons.append(f"{label}_COMPETITION_{key}_NON_FINITE_LOG_LOSS")
        elif float(loss) < 0.0:
            reasons.append(f"{label}_COMPETITION_{key}_NEGATIVE_LOG_LOSS")
        if "accuracy" in metrics:
            accuracy = metrics.get("accuracy")
            if not _is_finite_number(accuracy):
                reasons.append(f"{label}_COMPETITION_{key}_NON_FINITE_ACCURACY")
            elif float(accuracy) < 0.0 or float(accuracy) > 1.0:
                reasons.append(f"{label}_COMPETITION_{key}_ACCURACY_OUT_OF_RANGE")
    return reasons


def production_gate_settings() -> Dict[str, Any]:
    """The approved comparison policy a production status change is judged by.

    Built from the module defaults, never from caller overrides, so a training
    or experimental setting cannot loosen a promotion tolerance.
    """
    settings = _settings()
    settings["min_eval_samples"] = PRODUCTION_MIN_EVAL_SAMPLES
    return settings


def promotion_evidence(
    artifact: Dict[str, Any],
    settings: Optional[Dict[str, Any]] = None,
    *,
    require_incumbent: bool = True,
) -> Dict[str, Any]:
    """Check the stored evidence a status change must rest on, or fail closed.

    Promotion reads the *stored* metrics, so it must reject an artefact with no
    out-of-time period, too small a sample, no score, no per-competition
    evidence, or an incumbent that was never scored on the same fixtures. A
    first model instead needs a genuine ``no_incumbent`` evaluation; that is why
    ``require_incumbent=False`` is used only by ``establish_baseline``.

    ``settings`` is accepted for call compatibility only. The required sample is
    ``PRODUCTION_MIN_EVAL_SAMPLES``; the artefact's own ``min_eval_samples`` can
    raise that requirement but never lower it.
    """
    metrics = artifact.get("metrics") if isinstance(artifact, dict) else None
    required, stored_minimum = _production_required_samples(metrics)
    if not isinstance(metrics, dict):
        return {
            "ok": False,
            "reasons": ["NO_EVALUATION_METRICS"],
            "required_samples": required,
        }
    reasons: List[str] = []
    if metrics.get("primary_evaluation") != "validation":
        reasons.append("NO_OUT_OF_TIME_EVALUATION_PERIOD")
    samples = metrics.get("samples")
    if not isinstance(samples, int) or isinstance(samples, bool) or samples < required:
        reasons.append(f"INSUFFICIENT_EVALUATION_SAMPLE (needs {required})")
    if not _is_finite_number(metrics.get("log_loss")):
        reasons.append("CANDIDATE_NOT_SCORED")
    elif float(metrics["log_loss"]) < 0.0:
        reasons.append("CANDIDATE_NEGATIVE_LOG_LOSS")
    reasons.extend(_accuracy_reasons(metrics, "CANDIDATE"))
    candidate_samples_valid = (
        isinstance(samples, int) and not isinstance(samples, bool) and samples > 0
    )
    competition_reasons = _competition_evidence_reasons(
        metrics.get("by_competition"),
        "CANDIDATE",
        overall_samples=samples if candidate_samples_valid else None,
    )
    if competition_reasons:
        reasons.append("NO_PER_COMPETITION_EVIDENCE")
        reasons.extend(competition_reasons)
    expected_decision = "candidate_better_or_equal" if require_incumbent else "no_incumbent"
    decision = metrics.get("decision")
    if decision != expected_decision:
        reasons.append(f"DECISION_{str(decision).upper() or 'MISSING'}")
    if require_incumbent:
        if metrics.get("decision_promote") is not True:
            reasons.append("DECISION_DID_NOT_AUTHORISE_PROMOTION")
        incumbent = metrics.get("incumbent_on_validation")
        if not isinstance(incumbent, dict):
            reasons.append("NO_INCUMBENT_COMPARISON")
        else:
            if metrics.get("incumbent_evaluation_period") != "validation":
                reasons.append("INCUMBENT_NOT_SCORED_ON_VALIDATION")
            incumbent_samples = incumbent.get("samples")
            if (
                not isinstance(incumbent_samples, int)
                or isinstance(incumbent_samples, bool)
                or incumbent_samples < required
            ):
                reasons.append(f"INSUFFICIENT_INCUMBENT_EVIDENCE (needs {required})")
            if not _is_finite_number(incumbent.get("log_loss")):
                reasons.append("INCUMBENT_UNSCORED")
            elif float(incumbent["log_loss"]) < 0.0:
                reasons.append("INCUMBENT_NEGATIVE_LOG_LOSS")
            reasons.extend(_accuracy_reasons(incumbent, "INCUMBENT"))
            incumbent_samples_valid = (
                isinstance(incumbent_samples, int)
                and not isinstance(incumbent_samples, bool)
                and incumbent_samples > 0
            )
            incumbent_competition_reasons = _competition_evidence_reasons(
                incumbent.get("by_competition"),
                "INCUMBENT",
                overall_samples=(
                    incumbent_samples if incumbent_samples_valid else None
                ),
            )
            if incumbent_competition_reasons:
                reasons.append("NO_INCUMBENT_PER_COMPETITION_EVIDENCE")
                reasons.extend(incumbent_competition_reasons)
        verification = metrics.get("incumbent_verification")
        if not isinstance(verification, dict) or verification.get("verified") is not True:
            reasons.append("INCUMBENT_UNVERIFIED")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "required_samples": required,
        "stored_minimum": stored_minimum,
        "decision": decision,
    }


def _production_required_samples(metrics: Any) -> Tuple[int, Optional[int]]:
    """The sample a production status change needs, and the stored minimum.

    A stored ``min_eval_samples`` can only raise the bar. A candidate trained
    under a small experimental minimum is still judged by the production floor.
    """
    stored = None
    if isinstance(metrics, dict):
        value = metrics.get("min_eval_samples")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            stored = value
    return max(PRODUCTION_MIN_EVAL_SAMPLES, stored or 0), stored


def recompute_promotion_decision(
    artifact: Dict[str, Any],
    incumbent: Dict[str, Any],
) -> Dict[str, Any]:
    """Re-derive the candidate-versus-incumbent decision from stored metrics.

    A stored ``decision`` or ``decision_promote`` string is metadata, not proof.
    The comparison is re-run from the stored validation metrics under the
    approved policy, and the candidate must have evaluated the incumbent that is
    active now. A decision that does not reproduce is refused.
    """
    active_version = (incumbent or {}).get("version")
    metrics = artifact.get("metrics") if isinstance(artifact, dict) else None
    if not isinstance(metrics, dict):
        return {
            "ok": False,
            "reasons": ["NO_EVALUATION_METRICS"],
            "decision": None,
        }
    reasons: List[str] = []
    stored_incumbent = metrics.get("incumbent_on_validation")
    if not isinstance(stored_incumbent, dict):
        stored_incumbent = {}
    if artifact.get("parent_version") != active_version:
        reasons.append(
            f"PARENT_VERSION_MISMATCH (candidate parent "
            f"{artifact.get('parent_version')!r}, active incumbent {active_version!r})"
        )
    evaluated_against = stored_incumbent.get("version")
    if evaluated_against != active_version:
        reasons.append(
            f"INCUMBENT_CHANGED_SINCE_EVALUATION (evaluated against "
            f"{evaluated_against!r}, active incumbent {active_version!r}); "
            "retrain and re-evaluate against the current incumbent"
        )
    gate = production_gate_settings()
    # The stored blocks are passed through unchanged: a malformed block must
    # reach the validation, not be flattened into an empty one.
    candidate_metrics = {
        "samples": metrics.get("samples"),
        "log_loss": metrics.get("log_loss"),
        "by_competition": metrics.get("by_competition"),
    }
    if "accuracy" in metrics:
        candidate_metrics["accuracy"] = metrics.get("accuracy")
    incumbent_metrics = {
        "samples": stored_incumbent.get("samples"),
        "log_loss": stored_incumbent.get("log_loss"),
        "by_competition": stored_incumbent.get("by_competition"),
    }
    if "accuracy" in stored_incumbent:
        incumbent_metrics["accuracy"] = stored_incumbent.get("accuracy")
    recomputed = compare_candidate(candidate_metrics, incumbent_metrics, gate)
    if not recomputed["promote"]:
        reasons.append(
            f"RECOMPUTED_DECISION_{str(recomputed['decision']).upper()}: "
            + "; ".join(str(reason) for reason in recomputed["reasons"])
        )
    if metrics.get("decision") != recomputed["decision"]:
        reasons.append(
            f"STORED_DECISION_MISMATCH (stored {metrics.get('decision')!r}, "
            f"recomputed {recomputed['decision']!r})"
        )
    if metrics.get("decision_promote") is not recomputed["promote"]:
        reasons.append(
            "STORED_DECISION_FLAG_MISMATCH (stored "
            f"{metrics.get('decision_promote')!r}, recomputed "
            f"{recomputed['promote']!r})"
        )
    return {"ok": not reasons, "reasons": reasons, "decision": recomputed}


# ------------------------------------------------------------------- registry


def _connect():
    return storage._connect()


def ensure_schema() -> None:
    """Create the local artefact table (PostgreSQL schema is review-owned)."""
    conn, db_type = _connect()
    try:
        if db_type == "postgres":
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    raise TrainingError(
                        "model_artifacts is absent from PostgreSQL; apply the reviewed "
                        "migration before training in that deployment."
                    )
            return
        conn.executescript(_SQLITE_DDL)
        conn.commit()
    finally:
        conn.close()


def save_artifact(artifact: Dict[str, Any]) -> Dict[str, Any]:
    """Persist one immutable artefact row (candidate by default)."""
    ensure_schema()
    version = artifact["version"]
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            values = (
                version,
                artifact["sport"],
                artifact.get("status", "candidate"),
                artifact.get("created_at") or _now(),
                artifact["training_cutoff"],
                artifact["dataset_fingerprint"],
                json.dumps(artifact["params"], sort_keys=True),
                json.dumps(artifact["metrics"], sort_keys=True),
                artifact.get("parent_version"),
                artifact.get("feature_version") or getattr(config, "FEATURE_VERSION", None),
                artifact.get("notes"),
            )
            if db_type == "postgres":
                cur.execute(
                    f"INSERT INTO {TABLE} (version, sport, status, created_at, training_cutoff,"
                    " dataset_fingerprint, params_json, metrics_json, parent_version,"
                    " feature_version, notes) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT (version) DO NOTHING",
                    values,
                )
            else:
                conn.execute(
                    f"INSERT OR IGNORE INTO {TABLE} (version, sport, status, created_at,"
                    " training_cutoff, dataset_fingerprint, params_json, metrics_json,"
                    " parent_version, feature_version, notes)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    values,
                )
        conn.commit()
    finally:
        conn.close()
    artifact = dict(artifact)
    artifact["status"] = artifact.get("status", "candidate")
    return artifact


def get_artifact(version: str) -> Optional[Dict[str, Any]]:
    ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"SELECT version, sport, status, created_at, training_cutoff,"
                f" dataset_fingerprint, params_json, metrics_json, parent_version,"
                f" feature_version, notes FROM {TABLE} WHERE version = {placeholder}",
                (version,),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_artifact(row)


def _row_to_artifact(row) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    artifact = {
        "version": row[0],
        "sport": row[1],
        "status": row[2],
        "created_at": row[3],
        "training_cutoff": row[4],
        "dataset_fingerprint": row[5],
        "params": json.loads(row[6]),
        "metrics": json.loads(row[7]),
        "parent_version": row[8],
        "feature_version": row[9],
        "notes": row[10],
    }
    # Every load states whether the row may be used as a verified model.
    artifact["verification"] = artifact_verification(artifact)
    return artifact


def active_artifact(sport: str) -> Optional[Dict[str, Any]]:
    ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"SELECT version, sport, status, created_at, training_cutoff,"
                f" dataset_fingerprint, params_json, metrics_json, parent_version,"
                f" feature_version, notes FROM {TABLE}"
                f" WHERE sport = {placeholder} AND status = 'active'"
                " ORDER BY created_at DESC LIMIT 1",
                (sport,),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_artifact(row)


def list_artifacts(sport: str) -> List[Dict[str, Any]]:
    """Every stored artefact row for a sport, newest creation first.

    Point-in-time replay needs the whole registry, not only the active row: a
    retired artefact that already existed at a past decision time is still the
    model that was in production then. The caller verifies each row.
    """
    ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"SELECT version, sport, status, created_at, training_cutoff,"
                f" dataset_fingerprint, params_json, metrics_json, parent_version,"
                f" feature_version, notes FROM {TABLE}"
                f" WHERE sport = {placeholder}"
                " ORDER BY created_at DESC, version DESC",
                (sport,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [
        artifact
        for artifact in (_row_to_artifact(row) for row in rows)
        if artifact is not None
    ]


def _set_status(version: str, status: str) -> None:
    ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"UPDATE {TABLE} SET status = {placeholder} WHERE version = {placeholder}",
                (status, version),
            )
        conn.commit()
    finally:
        conn.close()


def _activation_candidate(version: str) -> Dict[str, Any]:
    """Load a version that may change production status, or fail closed."""
    candidate = get_artifact(version)
    if candidate is None:
        raise TrainingError(f"unknown model version: {version}")
    if candidate["status"] not in ("candidate", "active", "retired"):
        raise TrainingError(f"version {version} has unusable status {candidate['status']!r}")
    if candidate["sport"] == FOOTBALL:
        provenance = football_target_provenance(candidate.get("params") or {})
        if provenance != FOOTBALL_LIVE_TARGET:
            raise TrainingError(
                f"version {version} is not a verified {FOOTBALL_LIVE_TARGET}-trained "
                f"football model (found {provenance!r}); retrain it before promotion."
            )
    return candidate


def _activate_candidate(
    version: str,
    candidate: Dict[str, Any],
    incumbent: Optional[Dict[str, Any]],
    *,
    reason: str,
) -> Dict[str, Any]:
    """Atomically swap status and append activation history for one version."""
    # The instant the incumbent stops being production and the candidate starts.
    # It is recorded as an activation interval, never inferred later from status.
    promoted_at = _now()
    ensure_schema()
    # On PostgreSQL a missing activation table fails here, before any status
    # change, so a promotion never claims history it cannot durably write.
    model_activation.ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"UPDATE {TABLE} SET status = 'retired' WHERE sport = {placeholder}"
                f" AND status = 'active' AND version <> {placeholder}",
                (candidate["sport"], version),
            )
            cur.execute(
                f"UPDATE {TABLE} SET status = 'active' WHERE version = {placeholder}",
                (version,),
            )
            deactivation = None
            if incumbent is not None:
                # Closed first so a re-promotion of the same version closes its
                # previous interval instead of the one opened below.
                open_interval = model_activation.open_interval(
                    cur, db_type, incumbent["version"], candidate["sport"]
                )
                deactivation = model_activation.record_deactivation(
                    incumbent["version"],
                    candidate["sport"],
                    deactivated_at=promoted_at,
                    reason=f"superseded by {version}",
                    connection=(conn, db_type),
                )
                if not deactivation.get("persisted"):
                    raise TrainingError(
                        "incumbent deactivation was not persisted; promotion aborted"
                    )
                if deactivation["closed"]:
                    if open_interval is None or not model_activation.interval_is_closed(
                        cur, db_type, open_interval["activation_id"], promoted_at
                    ):
                        raise TrainingError(
                            "incumbent deactivation was not verified; promotion aborted"
                        )
                elif open_interval is not None or model_activation.has_history(
                    cur, db_type, incumbent["version"], candidate["sport"]
                ):
                    # An open interval or older history exists but nothing was
                    # closed: the registry and its history disagree.
                    raise TrainingError(
                        "incumbent had activation history that could not be closed; "
                        "promotion aborted"
                    )
            activation = model_activation.record_activation(
                version,
                candidate["sport"],
                activated_at=promoted_at,
                reason=reason,
                connection=(conn, db_type),
            )
            if not model_activation.activation_is_persisted(
                cur, db_type, activation["activation_id"]
            ):
                raise TrainingError(
                    "activation history was not persisted; promotion aborted"
                )
            cur.execute(
                f"SELECT COUNT(*) FROM {TABLE} WHERE sport = {placeholder}"
                " AND status = 'active'",
                (candidate["sport"],),
            )
            active_count = int(cur.fetchone()[0])
            if active_count != 1:
                raise TrainingError(
                    f"promotion would leave {active_count} active "
                    f"{candidate['sport']} models"
                )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return {
        "promoted": version,
        "previous_active": incumbent["version"] if incumbent else None,
        "sport": candidate["sport"],
        "promoted_at": promoted_at,
        "activation": activation,
        "previous_deactivation": deactivation,
    }


def promote(version: str, settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Promote one candidate over a verified, scored incumbent.

    A promotion needs all of these, and refuses the version otherwise:

    * an active baseline model for the sport (a first model is established with
      ``establish_baseline``, never by promoting an uncompared candidate);
    * stored evaluation evidence at or above the production minimum, with both
      the candidate and the incumbent scored out of time on the same fixtures;
    * a decision that reproduces from the stored metrics under the approved
      policy, taken against the incumbent that is active now;
    * a dataset fingerprint that still matches the data rebuilt at the
      candidate's training cutoff, so a late-arriving result cannot be hidden.

    A direct call therefore goes through exactly the same gates as
    ``run_training(promote_if_better=True)``.
    """
    candidate = _activation_candidate(version)
    incumbent = active_artifact(candidate["sport"])
    if incumbent is None:
        raise TrainingError(
            f"no active {candidate['sport']} baseline exists; a candidate cannot "
            "be promoted without a scored comparison. Establish the baseline "
            "explicitly first."
        )
    if incumbent["version"] == version:
        raise TrainingError(f"version {version} is already the active model")
    evidence = promotion_evidence(candidate, settings, require_incumbent=True)
    if not evidence["ok"]:
        raise TrainingError(
            f"version {version} has no valid promotion evidence: "
            + "; ".join(evidence["reasons"])
        )
    # The stored decision is not trusted: it is recomputed from the stored
    # metrics and bound to the incumbent that is active now.
    recomputed = recompute_promotion_decision(candidate, incumbent)
    if not recomputed["ok"]:
        raise TrainingError(
            f"version {version} has no valid promotion decision: "
            + "; ".join(recomputed["reasons"])
        )
    verify_candidate_freshness(candidate)
    return _activate_candidate(version, candidate, incumbent, reason="promote")


def establish_baseline(
    version: str,
    *,
    reason: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Make the first scored, verified model of a sport the production baseline.

    This is the only way a model with no incumbent can become active. It is an
    explicit operator act with a recorded reason, not an automatic promotion: the
    candidate must still carry a real out-of-time evaluation, a verified target
    and a fresh fingerprint. Afterwards every further model must beat it through
    ``promote``.
    """
    if not str(reason or "").strip():
        raise TrainingError("establishing a baseline requires an explicit reason")
    candidate = _activation_candidate(version)
    if candidate["status"] != "candidate":
        raise TrainingError(
            f"version {version} has status {candidate['status']!r}; only a candidate "
            "can be established as the baseline"
        )
    if active_artifact(candidate["sport"]) is not None:
        raise TrainingError(
            f"an active {candidate['sport']} model already exists; use promote() "
            "with a scored comparison"
        )
    evidence = promotion_evidence(candidate, settings, require_incumbent=False)
    if not evidence["ok"]:
        raise TrainingError(
            f"version {version} has no valid baseline evidence: "
            + "; ".join(evidence["reasons"])
        )
    verify_candidate_freshness(candidate)
    return _activate_candidate(version, candidate, None, reason=f"baseline: {reason}")


def rollback(sport: str, reason: str, expected_active_version: Optional[str] = None) -> Dict[str, Any]:
    """Restore the most recently retired model for a sport.

    Rollback must be reproducible and must never guess: when the caller names the
    expected active version, a mismatch aborts instead of rolling back a model
    someone else promoted.
    """
    current = active_artifact(sport)
    if current is None:
        raise TrainingError(f"no active {sport} model to roll back from.")
    if expected_active_version and current["version"] != expected_active_version:
        raise TrainingError(
            f"active {sport} model changed: expected {expected_active_version}, found {current['version']}."
        )
    ensure_schema()
    model_activation.ensure_schema()
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(
                f"SELECT version, sport, status, created_at, training_cutoff,"
                f" dataset_fingerprint, params_json, metrics_json, parent_version,"
                f" feature_version, notes FROM {TABLE} WHERE sport = {placeholder}"
                f" AND status = 'retired' AND version <> {placeholder}"
                " ORDER BY created_at DESC LIMIT 1",
                (sport, current["version"]),
            )
            row = cur.fetchone()
            if row is None:
                raise TrainingError(f"no retired {sport} model available to restore.")
            candidate = _row_to_artifact(row)
            if candidate is None:
                raise TrainingError(f"no retired {sport} model available to restore.")
            # Fail closed: a football artifact must prove the same verified
            # regulation-target provenance required by promote() before it can be
            # restored. Legacy, missing, unsupported or otherwise unverified rows
            # abort rollback before any status changes.
            if sport == FOOTBALL:
                verification = candidate.get("verification") or artifact_verification(candidate)
                provenance = football_target_provenance(candidate.get("params") or {})
                if not verification.get("verified") or provenance != FOOTBALL_LIVE_TARGET:
                    raise TrainingError(
                        f"version {candidate['version']} is not a verified "
                        f"{FOOTBALL_LIVE_TARGET}-trained football model "
                        f"(found {provenance!r}); retrain it before rollback."
                    )
            # The restored version is the exact artifact that was verified above,
            # not a separately reloaded or different row.
            restored = candidate["version"]
            restored_at = _now()
            cur.execute(
                f"UPDATE {TABLE} SET status = 'retired' WHERE version = {placeholder}",
                (current["version"],),
            )
            cur.execute(
                f"UPDATE {TABLE} SET status = 'active' WHERE version = {placeholder}",
                (restored,),
            )
            # A rollback is a genuine activation change, so it is added to the
            # same append-only history instead of rewriting the previous
            # promotion. Both writes share this transaction: a failure leaves
            # the status exactly as it was.
            open_interval = model_activation.open_interval(
                cur, db_type, current["version"], sport
            )
            deactivation = model_activation.record_deactivation(
                current["version"],
                sport,
                deactivated_at=restored_at,
                reason=f"rollback to {restored}: {reason}",
                connection=(conn, db_type),
            )
            if not deactivation.get("persisted"):
                raise TrainingError(
                    "incumbent deactivation was not persisted; rollback aborted"
                )
            if deactivation["closed"]:
                if open_interval is None or not model_activation.interval_is_closed(
                    cur, db_type, open_interval["activation_id"], restored_at
                ):
                    raise TrainingError(
                        "incumbent deactivation was not verified; rollback aborted"
                    )
            elif open_interval is not None or model_activation.has_history(
                cur, db_type, current["version"], sport
            ):
                raise TrainingError(
                    "incumbent had activation history that could not be closed; "
                    "rollback aborted"
                )
            activation = model_activation.record_activation(
                restored,
                sport,
                activated_at=restored_at,
                reason=f"rollback: {reason}",
                connection=(conn, db_type),
            )
            if not model_activation.activation_is_persisted(
                cur, db_type, activation["activation_id"]
            ):
                raise TrainingError(
                    "restored activation history was not persisted; rollback aborted"
                )
            cur.execute(
                f"SELECT COUNT(*) FROM {TABLE} WHERE sport = {placeholder}"
                " AND status = 'active'",
                (sport,),
            )
            active_count = int(cur.fetchone()[0])
            if active_count != 1:
                raise TrainingError(
                    f"rollback would leave {active_count} active {sport} models"
                )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return {
        "sport": sport,
        "rolled_back_from": current["version"],
        "restored": restored,
        "reason": reason,
        "restored_at": restored_at,
        "activation": activation,
        "previous_deactivation": deactivation,
    }


# ---------------------------------------------------------------- orchestration


def train_candidate(
    sport: str,
    dataset: Dict[str, Any],
    *,
    settings: Optional[Dict[str, Any]] = None,
    incumbent: Optional[Dict[str, Any]] = None,
    persist: bool = True,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Fit a candidate on the train split and evaluate it out of time.

    The candidate is only saved as a ``candidate`` artefact; promotion is a
    separate, auditable call. Nothing is written when the evidence is too small.
    """
    settings = _settings(settings)
    if dataset.get("sport") != sport:
        raise TrainingError("dataset sport does not match the training request.")
    model_target = DEFAULT_FIT_TARGET[sport]
    split = chronological_split(dataset, settings)
    if len(split["train"]) < int(settings["min_train_samples"]):
        return {
            "sport": sport,
            "status": "insufficient_training_data",
            "dataset": {
                "fingerprint": dataset.get("fingerprint"),
                "rows": dataset.get("row_count"),
                "cutoff": dataset.get("cutoff"),
            },
            "split_sizes": {k: len(v) for k, v in split.items()},
            "eligibility": dataset.get("eligibility"),
            "training_target": model_target,
            "required_train_samples": int(settings["min_train_samples"]),
            "candidate": None,
            "decision": {"promote": False, "decision": "insufficient_evidence",
                          "reasons": ["training sample below minimum"]},
        }
    if sport == FOOTBALL:
        params = fit_football_model(split["train"], settings)
    else:
        params = fit_basketball_model(split["train"], settings)

    validation = evaluate_model(params, sport, split["validation"])
    holdout = evaluate_model(params, sport, split["holdout"])

    # Selection sees the validation period only. The final holdout is scored
    # afterwards and reported on its own; it never feeds the promotion gate, so
    # no amount of holdout knowledge can influence which model is chosen.
    incumbent_metrics: Optional[Dict[str, Any]] = None
    incumbent_period: Optional[str] = None
    if incumbent and isinstance(incumbent.get("params"), dict):
        # Re-score the incumbent on this candidate's validation rows so the two
        # models are compared over an identical period on identical fixtures.
        incumbent_metrics = evaluate_model(incumbent["params"], sport, split["validation"])
        incumbent_metrics["version"] = incumbent.get("version")
        incumbent_metrics["evaluation"] = "validation"
        incumbent_period = "validation"
    elif incumbent:
        incumbent_metrics = incumbent.get("metrics")
        # Stored metrics were scored on an unknown period, so they cannot prove
        # a same-fixture comparison. The promotion gate refuses them later.
        incumbent_period = "stored_metrics"
    decision = compare_candidate(validation, incumbent_metrics, settings)

    dataset_fingerprint = fingerprint_for(dataset, model_target)
    if sport == BASKETBALL and params.get("calibration_version"):
        # Bind the calibration to the exact dataset it was fitted from, so the
        # verifier can reject a calibrator carried onto another dataset.
        params["calibration_dataset_fingerprint"] = dataset_fingerprint
    version = artifact_version(sport, model_target, dataset["cutoff"], dataset_fingerprint)
    artifact = {
        "version": version,
        "sport": sport,
        "status": "candidate",
        "created_at": _now(),
        "training_cutoff": dataset["cutoff"],
        "dataset_fingerprint": dataset_fingerprint,
        "params": params,
        "metrics": {
            # The headline figure is the selection period, never a blend of the
            # selection period and the untouched holdout.
            **validation,
            "primary_evaluation": "validation",
            "validation": validation,
            "holdout": holdout,
            "holdout_used_for_selection": False,
            "incumbent_on_validation": incumbent_metrics,
            "incumbent_verification": (
                artifact_verification(incumbent) if incumbent else None
            ),
            "dataset_rows": dataset.get("row_count"),
            "train_samples": len(split["train"]),
            "decision": decision["decision"],
            "decision_promote": bool(decision["promote"]),
            "decision_reasons": decision["reasons"],
            "incumbent_evaluation_period": incumbent_period,
            "min_eval_samples": int(settings["min_eval_samples"]),
        },
        "parent_version": (incumbent or {}).get("version"),
        "feature_version": getattr(config, "FEATURE_VERSION", None),
        "notes": notes,
    }
    saved = save_artifact(artifact) if persist else artifact
    return {
        "sport": sport,
        "status": "trained",
        "version": version,
        "dataset": {
            "fingerprint": dataset_fingerprint,
            "fingerprints": dataset_fingerprints(dataset),
            "rows": dataset.get("row_count"),
            "cutoff": dataset.get("cutoff"),
            "rejected": dataset.get("rejected"),
            "eligibility": dataset.get("eligibility"),
        },
        "split_sizes": {k: len(v) for k, v in split.items()},
        "training_target": model_target,
        "candidate": saved,
        "metrics": artifact["metrics"],
        "decision": decision,
        "promotion_applied": False,
    }


def run_training(
    sport: str,
    cutoff: str,
    rows: Optional[Iterable[Dict[str, Any]]] = None,
    *,
    settings: Optional[Dict[str, Any]] = None,
    promote_if_better: bool = False,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """End-to-end: build the frozen dataset, train, gate, optionally promote."""
    if rows is None:
        rows = load_rows(sport, cutoff)
    rows = list(rows)
    # The stored provider payload carries the score breakdown an AET/PEN fixture
    # needs for its regulation target. The normal database path must supply it,
    # otherwise those rows silently lose their 90-minute score.
    dataset = build_dataset(sport, rows, cutoff, raw_rows=raw_rows_mapping(rows))
    incumbent = active_artifact(sport)
    result = train_candidate(
        sport,
        dataset,
        settings=settings,
        incumbent=incumbent,
        notes=notes,
    )
    if (
        promote_if_better
        and incumbent is not None
        and result.get("status") == "trained"
        and result["decision"]["promote"]
    ):
        result["promotion"] = promote(result["version"])
        result["promotion_applied"] = True
    return result


def _resolve_basketball_canonical(record: Dict[str, Any], side: str) -> Optional[str]:
    """Resolve a basketball row's team to its verified canonical id.

    Uses the same resolver as the live prediction path, so training and
    inference share one identity representation. Returns None when no verified
    mapping (including the scoped espn_nba -> espn_url alias) exists; the row
    then stays unresolved and is excluded rather than falling back to a raw
    provider id.
    """
    if side == "home":
        name = record.get("home_team")
        provider_id = record.get("home_team_id")
    else:
        name = record.get("away_team")
        provider_id = record.get("away_team_id")
    provider = str(record.get("source") or "").strip()
    league_id = record.get("league_id")
    try:
        resolved = team_identity.resolve_canonical_team_id(
            name, provider, provider_id, league_id=league_id, sport=BASKETBALL
        )
    except Exception:
        return None
    return str(resolved) if resolved is not None else None


# ---------------------------------------------------------------- source rows


_ROW_SQL = {
    FOOTBALL: (
        "SELECT fixture_id, league_id, season, kickoff_at, status_short, home_team,"
        " away_team, home_goals, away_goals, canonical_home_id, canonical_away_id, source,"
        " raw_json"
        " FROM historical_fixtures WHERE kickoff_at < %s AND home_goals IS NOT NULL"
        " AND away_goals IS NOT NULL ORDER BY kickoff_at"
    ),
    BASKETBALL: (
        "SELECT game_id, league_id, season, game_date, status_short, home_team,"
        " away_team, home_points, away_points, home_team_id, away_team_id, source, raw_json"
        " FROM historical_basketball_games WHERE game_date < %s AND home_points IS NOT NULL"
        " AND away_points IS NOT NULL ORDER BY game_date"
    ),
}
_ROW_FIELDS = {
    FOOTBALL: [
        "fixture_id", "league_id", "season", "kickoff_at", "status_short", "home_team",
        "away_team", "home_goals", "away_goals", "canonical_home_id", "canonical_away_id",
        "source", "raw_json",
    ],
    BASKETBALL: [
        "game_id", "league_id", "season", "game_date", "status_short", "home_team",
        "away_team", "home_points", "away_points", "home_team_id", "away_team_id", "source",
        "raw_json",
    ],
}


def load_rows(sport: str, cutoff: str) -> List[Dict[str, Any]]:
    """Read completed historical rows before ``cutoff`` from the configured DB.

    The stored provider payload (``raw_json``) is read with the row so a later
    AET/PEN fixture can recover its regulation score. A PostgreSQL JSONB value
    arrives as a dict and a SQLite TEXT value arrives as a JSON string; both are
    decoded by :func:`raw_rows_mapping`, never guessed.
    """
    if sport not in _ROW_SQL:
        raise TrainingError(f"unsupported sport: {sport}")
    conn, db_type = _connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            placeholder = "%s" if db_type == "postgres" else "?"
            cur.execute(_ROW_SQL[sport].replace("%s", placeholder), (str(cutoff),))
            rows = cur.fetchall()
    finally:
        conn.close()
    fields = _ROW_FIELDS[sport]
    result = [dict(zip(fields, row)) for row in rows]
    if sport == BASKETBALL:
        for record in result:
            if record.get("canonical_home_id") is None:
                record["canonical_home_id"] = _resolve_basketball_canonical(
                    record, "home"
                )
            if record.get("canonical_away_id") is None:
                record["canonical_away_id"] = _resolve_basketball_canonical(
                    record, "away"
                )
    return result


def _decode_raw_payload(value: Any) -> Optional[Dict[str, Any]]:
    """Decode one stored provider payload. Never invents one from a bad value."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def raw_rows_mapping(
    rows: Iterable[Dict[str, Any]],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Map ``(source, fixture_id)`` to the stored provider payload.

    This is the shape ``build_dataset`` expects. Rows with no readable payload
    are omitted, which leaves their regulation target unavailable rather than
    fabricated.
    """
    payloads: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        fixture_id = row.get("fixture_id")
        if fixture_id is None:
            fixture_id = row.get("game_id")
        if fixture_id is None:
            continue
        payload = _decode_raw_payload(row.get("raw_json"))
        if payload is None:
            continue
        payloads[(str(row.get("source") or ""), str(fixture_id))] = payload
    return payloads


def rebuild_fingerprint(
    sport: str, cutoff: str, target: Optional[str] = None
) -> str:
    """Fingerprint of the dataset rebuilt at ``cutoff`` from current history."""
    if sport not in SUPPORTED_SPORTS:
        raise TrainingError(f"unsupported sport: {sport}")
    rows = load_rows(sport, cutoff)
    dataset = build_dataset(sport, rows, cutoff, raw_rows=raw_rows_mapping(rows))
    return fingerprint_for(dataset, target)


def _artifact_target(artifact: Dict[str, Any]) -> str:
    sport = str(artifact.get("sport") or "")
    if sport == FOOTBALL:
        declared = (artifact.get("params") or {}).get("training_target")
        if declared in historical_target_policy.FIT_TARGETS:
            return declared
        return FOOTBALL_LIVE_TARGET
    return DEFAULT_FIT_TARGET.get(sport, "final")


def verify_candidate_freshness(artifact: Dict[str, Any]) -> Dict[str, Any]:
    """Prove a candidate's fingerprint still describes the data at its cutoff.

    A fixture that completed late but carries an earlier kickoff changes the set
    of rows the candidate should have been fitted on. The fingerprint is rebuilt
    from current history (with the raw-score evidence) and compared with the
    stored value. A mismatch is final: the candidate is stale and must be
    retrained and re-evaluated. Nothing is silently rewritten.
    """
    version = artifact.get("version")
    cutoff = artifact.get("training_cutoff")
    stored = artifact.get("dataset_fingerprint")
    if not cutoff or not stored:
        raise TrainingError(
            f"version {version} has no stored cutoff/fingerprint; freshness cannot be proven"
        )
    target = _artifact_target(artifact)
    current = rebuild_fingerprint(str(artifact.get("sport")), str(cutoff), target)
    if str(stored) != current:
        raise TrainingError(
            f"version {version} is stale: its stored {target} fingerprint no longer "
            "matches the data rebuilt at its training cutoff; retrain and "
            "re-evaluate it before promotion"
        )
    return {"fingerprint": current, "target": target, "cutoff": str(cutoff)}


def _wilson_interval(correct: int, samples: int, z: float = 1.96) -> Tuple[float, float]:
    """95% Wilson score interval for a binomial proportion."""
    if samples <= 0:
        return (0.0, 1.0)
    p = correct / samples
    denominator = 1.0 + (z * z) / samples
    centre = (p + (z * z) / (2 * samples)) / denominator
    half = (
        z * math.sqrt(p * (1 - p) / samples + (z * z) / (4 * samples * samples))
    ) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def _pick_metrics(params, sport: str, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    labels = ["home", "draw", "away"] if sport == FOOTBALL else ["home", "away"]
    probabilities: List[Dict[str, float]] = []
    outcomes: List[str] = []
    skipped = 0
    missing_targets = 0
    ineligible = 0
    for row in rows:
        if not fixture_identity.is_model_eligible(row, sport):
            ineligible += 1
            continue
        prediction = predict(params, sport, row["home"], row["away"])
        if prediction is None:
            skipped += 1
            continue
        actual = _normalise_result_label(
            historical_target_policy.target_match_result(row, sport), sport
        )
        if actual is None:
            missing_targets += 1
            continue
        probabilities.append(prediction)
        outcomes.append(actual)
    if not probabilities:
        return {
            "samples": 0,
            "skipped_unseen_teams": skipped,
            "missing_targets": missing_targets,
            "excluded_ineligible_identity": ineligible,
            "accuracy": None,
        }
    correct = sum(
        1
        for probs, actual in zip(probabilities, outcomes)
        if max(labels, key=lambda label: _probability_of(probs, label, labels)) == actual
    )
    low, high = _wilson_interval(correct, len(outcomes))
    return {
        "samples": len(outcomes),
        "skipped_unseen_teams": skipped,
        "missing_targets": missing_targets,
        "excluded_ineligible_identity": ineligible,
        "correct": correct,
        "incorrect": len(outcomes) - correct,
        "accuracy": correct / len(outcomes),
        "accuracy_ci95": [low, high],
        "log_loss": _log_loss(probabilities, outcomes, labels),
        "brier": _brier(probabilities, outcomes, labels),
        "calibration": _calibration(probabilities, outcomes, labels),
    }


def _calibration(
    probabilities: Sequence[Dict[str, float]],
    outcomes: Sequence[str],
    labels: Sequence[str],
    bins: Sequence[float] = (0.0, 0.35, 0.45, 0.55, 0.65, 1.0001),
) -> Dict[str, Any]:
    """Reliability table for the primary pick's stated probability.

    Each row compares the picking model's confidence with what actually
    happened in that confidence band, so an over-confident model is visible
    instead of being hidden behind an accuracy figure.
    """
    buckets: Dict[str, Dict[str, Any]] = {}
    for probs, actual in zip(probabilities, outcomes):
        label = max(labels, key=lambda item: _probability_of(probs, item, labels))
        confidence = _probability_of(probs, label, labels)
        for lower, upper in zip(bins, bins[1:]):
            if lower <= confidence < upper:
                key = f"{lower:.2f}-{min(upper, 1.0):.2f}"
                bucket = buckets.setdefault(
                    key, {"samples": 0, "probability_sum": 0.0, "correct": 0}
                )
                bucket["samples"] += 1
                bucket["probability_sum"] += confidence
                bucket["correct"] += 1 if label == actual else 0
                break
    table: Dict[str, Any] = {}
    for key, bucket in sorted(buckets.items()):
        samples = bucket["samples"]
        table[key] = {
            "samples": samples,
            "mean_confidence": bucket["probability_sum"] / samples,
            "observed_rate": bucket["correct"] / samples,
        }
    return table


def primary_pick_report(
    params: Dict[str, Any],
    sport: str,
    rows: Sequence[Dict[str, Any]],
    *,
    target: float = 0.70,
    min_samples: int = 500,
) -> Dict[str, Any]:
    """Formal accuracy target for the primary pick, reported honestly.

    The primary output is the model's top 1X2 selection for football and its top
    moneyline selection for basketball. Football and basketball are never pooled,
    and when rows carry a ``prediction_context`` the PRE_MATCH and LIVE cohorts are
    reported separately. A high predicted probability is not treated as evidence
    of high accuracy: both metrics are returned.

    The target is only *met* when the observed accuracy reaches it on at least
    ``min_samples`` independently settled predictions. A narrower interval, a
    single competition or a cherry-picked market cannot substitute for sample
    size.
    """
    overall = _pick_metrics(params, sport, rows)
    by_competition: Dict[str, Any] = {}
    by_context: Dict[str, Any] = {}
    for row in rows:
        competition = str(row.get("league_id"))
        by_competition.setdefault(competition, []).append(row)
        context = row.get("prediction_context")
        if context:
            by_context.setdefault(str(context), []).append(row)
    report = {
        "sport": sport,
        "primary_market": "match_result_1x2" if sport == FOOTBALL else "moneyline",
        "target": float(target),
        "min_samples": int(min_samples),
        "overall": overall,
        "by_competition": {
            key: _pick_metrics(params, sport, subset)
            for key, subset in sorted(by_competition.items())
        },
        "by_context": {
            key: _pick_metrics(params, sport, subset)
            for key, subset in sorted(by_context.items())
        },
        "caveat": (
            "Accuracy is the observed top-pick hit rate on settled predictions; "
            "predicted probabilities are reported separately as calibration metrics."
        ),
    }
    accuracy = overall.get("accuracy")
    if overall.get("samples", 0) < int(min_samples) or accuracy is None:
        report["status"] = "insufficient_sample"
        report["target_met"] = False
    elif accuracy >= float(target):
        report["status"] = "target_met"
        report["target_met"] = True
    else:
        report["status"] = "target_not_met"
        report["target_met"] = False
    return report


__all__ = [
    "FOOTBALL",
    "BASKETBALL",
    "TrainingError",
    "build_dataset",
    "chronological_split",
    "target_fingerprint",
    "dataset_fingerprints",
    "fingerprint_for",
    "artifact_version",
    "football_target_provenance",
    "artifact_verification",
    "fit_football_model",
    "fit_basketball_model",
    "model_eligible_rows",
    "predict",
    "predict_football_full",
    "evaluate_model",
    "compare_candidate",
    "save_artifact",
    "get_artifact",
    "active_artifact",
    "promote",
    "establish_baseline",
    "PRODUCTION_MIN_EVAL_SAMPLES",
    "production_gate_settings",
    "promotion_evidence",
    "recompute_promotion_decision",
    "verify_candidate_freshness",
    "rebuild_fingerprint",
    "rollback",
    "train_candidate",
    "run_training",
    "load_rows",
    "raw_rows_mapping",
    "primary_pick_report",
]
