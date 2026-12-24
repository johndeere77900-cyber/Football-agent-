"""Load the promoted, versioned model artefact for the live prediction paths.

``model_training`` fits and versions the underlying attack/defence (football) and
offence/defence (basketball) parameters. This module is the bridge between that
registry and the production predictors: it resolves the *active* artefact for a
sport and converts it into the inputs ``prediction_engine`` and
``basketball_model`` already consume.

Rules:

* An artefact is only consulted when it is ``active``; training writes
  ``candidate`` rows and promotion is a separate operator call.
* A team the artefact never saw is refused (``None``), never assigned a default
  strength. The caller then keeps its existing feature path.
* The artefact version is returned with every conversion so the prediction
  contract and the immutable snapshot record exactly which model produced the
  numbers.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Iterable, List, Optional

import config
import model_training

_CACHE_TTL_SECONDS = 60.0
_cache: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()


def load_active(sport: str, *, refresh: bool = False, ttl: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Return the active artefact for ``sport``, cached briefly.

    A missing table/version is not an error: it means the deployment is still on
    the built-in feature model, which stays the fallback.
    """
    now = time.monotonic()
    ttl = _CACHE_TTL_SECONDS if ttl is None else float(ttl)
    with _lock:
        entry = _cache.get(sport)
        if not refresh and entry is not None and now - entry["at"] < ttl:
            return entry["artifact"]
    try:
        import model_training

        artifact = model_training.active_artifact(sport)
    except Exception:
        artifact = None
    with _lock:
        _cache[sport] = {"at": now, "artifact": artifact}
    return artifact


def clear_cache(sport: Optional[str] = None) -> None:
    with _lock:
        if sport is None:
            _cache.clear()
        else:
            _cache.pop(sport, None)


def _candidates(values: Iterable[Any]) -> List[str]:
    seen: List[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def _resolve(strengths: Dict[str, Any], values: Iterable[Any]) -> Optional[str]:
    for candidate in _candidates(values):
        if candidate in strengths:
            return candidate
    return None


def _sample_count(params: Dict[str, Any], home: str, away: str) -> int:
    counts = params.get("team_matches") or {}
    values = []
    for team in (home, away):
        try:
            values.append(int(counts.get(team) or 0))
        except (TypeError, ValueError):
            values.append(0)
    if not values or min(values) <= 0:
        return 0
    return min(values)


def _min_team_sample() -> int:
    """The shared minimum completed-match count a trained artefact may use.

    One threshold for both sports: it is the same number the historical feature
    path already treats as sufficient evidence.
    """
    try:
        value = int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
    except (TypeError, ValueError):
        return 5
    return value if value > 0 else 5


def _provenance(artifact: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "model_version": artifact.get("version"),
        "model_source": "trained_artifact",
        "dataset_fingerprint": artifact.get("dataset_fingerprint"),
        "training_cutoff": artifact.get("training_cutoff"),
        "feature_version": artifact.get("feature_version"),
    }


def football_features(
    artifact: Optional[Dict[str, Any]],
    home_candidates: Iterable[Any],
    away_candidates: Iterable[Any],
    league_id: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Convert a football artefact into engine features, or ``None``.

    The engine keeps its multiplicative Poisson form, so the per-team attack and
    defence factors are passed through unchanged; the separately learned home and
    away base goal rates are supplied per side instead of one league average.

    ``None`` means "do not score this fixture with the artefact": an unseen team,
    or a competition the artefact itself declares ineligible because its teams
    have too few repeated meetings for a strength estimate to be trustworthy. The
    caller then keeps its existing feature path, so a weak competition is never
    forced through a model that has no evidence for it.
    """
    if not artifact:
        return None
    params = artifact.get("params") or {}
    if params.get("kind") != "football_poisson_strengths":
        return None
    # Fail closed: only a verified regulation-trained artifact may feed the 1X2
    # path. A legacy row with no target metadata is not treated as regulation.
    if model_training.football_target_provenance(params) != "regulation":
        return None
    if league_id is not None:
        competition = (params.get("competitions") or {}).get(str(league_id))
        if competition is not None and not competition.get("eligible"):
            return None
    attack = params.get("attack") or {}
    defence = params.get("defence") or {}
    home = _resolve(attack, home_candidates)
    away = _resolve(attack, away_candidates)
    if home is None or away is None or home == away:
        return None
    if home not in defence or away not in defence:
        return None
    try:
        league_home = float(params["league_home_goals"])
        league_away = float(params["league_away_goals"])
    except (KeyError, TypeError, ValueError):
        return None
    if league_home <= 0 or league_away <= 0:
        return None
    sample_count = _sample_count(params, home, away)
    if sample_count < _min_team_sample():
        # Without enough real per-team matches the uncertainty model would be fed
        # a fabricated count, so the artefact declines the fixture instead. The
        # stored count is used as-is and never substituted.
        return None
    features = {
        "home_attack": float(attack[home]),
        "home_defence": float(defence[home]),
        "away_attack": float(attack[away]),
        "away_defence": float(defence[away]),
        "league_avg_goals": league_home,
        "home_league_avg_goals": league_home,
        "away_league_avg_goals": league_away,
        "sample_count": sample_count,
        "h2h_available": False,
        "feature_coverage": 1.0,
    }
    features.update(_provenance(artifact))
    features["team_key"] = {"home": home, "away": away}
    return features


def basketball_points(
    artifact: Optional[Dict[str, Any]],
    home_candidates: Iterable[Any],
    away_candidates: Iterable[Any],
) -> Optional[Dict[str, Any]]:
    """Convert a basketball artefact into expected points for one game."""
    if not artifact:
        return None
    params = artifact.get("params") or {}
    if not model_training.basketball_params_verified(params):
        return None
    # Prediction and promotion must agree: an artifact the verifier refuses can
    # never drive a live prediction, even if its ratings look usable.
    if not model_training.artifact_verification(artifact).get("verified"):
        return None
    offence = params.get("offence") or {}
    defence = params.get("defence") or {}
    home = _resolve(offence, home_candidates)
    away = _resolve(offence, away_candidates)
    if home is None or away is None or home == away:
        return None
    if home not in defence or away not in defence:
        return None
    try:
        league_avg = float(params["league_average_points"])
        home_edge = float(params["home_edge"])
        margin_std = float(params.get("margin_std_dev") or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if league_avg <= 0 or margin_std <= 0:
        return None
    sample_count = _sample_count(params, home, away)
    if sample_count < _min_team_sample():
        # The same minimum team evidence is required for basketball, so a thin
        # estimate is declined instead of scored with an optimistic certainty.
        return None
    payload = {
        "expected_home": league_avg * float(offence[home]) * float(defence[away]) + home_edge / 2.0,
        "expected_away": league_avg * float(offence[away]) * float(defence[home]) - home_edge / 2.0,
        "margin_std_dev": margin_std,
        "sample_count": sample_count,
        "team_key": {"home": home, "away": away},
    }
    payload.update(_provenance(artifact))
    return payload


__all__ = ["load_active", "clear_cache", "football_features", "basketball_points"]
