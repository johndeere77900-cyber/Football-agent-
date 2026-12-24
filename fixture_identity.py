"""Shared logical fixture identity and deterministic deduplication.

The historical dataset used a directed ``(kickoff, home, away)`` key. That key
cannot see the same real fixture recorded with the two teams reversed, and it
does not make the identity policy auditable. This module defines one shared
policy for every historical training and evaluation population.

Policy
------
* Identity is scoped by sport and competition.
* The kickoff instant is normalised to UTC before comparison.
* Both canonical team ids are required for a *resolved* identity. A record
  without both ids stays unresolved and is never given a synthetic id.
* Home/away orientation is not part of a resolved identity: ``A v B`` and
  ``B v A`` at the same instant are the same fixture. The canonical team pair
  is stored in a stable order.
* Two different resolved fixtures at the same instant that share a team are
  impossible in one competition. Both are quarantined instead of merged.
* Duplicate records with conflicting scores are quarantined, not averaged.
* Every original record and its provenance is retained on the collapsed row.

The functions are pure and deterministic. Running the policy twice over its own
output produces the same accepted population.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LOGICAL_IDENTITY_POLICY_VERSION = "logical-fixture-identity-v2"
MODEL_ELIGIBILITY_POLICY_VERSION = "model-eligibility-v2"


def _parse_instant(value: Any) -> Optional[_dt.datetime]:
    if value is None or value == "":
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(_dt.timezone.utc)


def normalize_kickoff(value: Any) -> str:
    """A UTC instant string, or the stripped literal when it cannot be parsed.

    An unparseable value is never guessed to be equal to another value.
    """
    parsed = _parse_instant(value)
    if parsed is None:
        return str(value or "").strip()
    return parsed.isoformat()


def competition_of(record: Dict[str, Any]) -> str:
    if record.get("league_id") is not None:
        return str(record.get("league_id"))
    league = record.get("league")
    if isinstance(league, dict) and league.get("id") is not None:
        return str(league.get("id"))
    if record.get("competition") is not None:
        return str(record.get("competition"))
    return ""


def kickoff_of(record: Dict[str, Any]) -> str:
    value = (
        record.get("kickoff_at")
        or record.get("game_date")
        or record.get("kickoff")
    )
    if value is None:
        fixture = record.get("fixture")
        if isinstance(fixture, dict):
            value = fixture.get("date")
    return normalize_kickoff(value)


def _source_of(record: Dict[str, Any]) -> str:
    provenance = record.get("provider_provenance")
    if isinstance(provenance, dict) and provenance.get("provider"):
        return str(provenance.get("provider"))
    return str(record.get("source") or "")


def _fixture_id_of(record: Dict[str, Any]) -> Optional[str]:
    value = record.get("fixture_id") or record.get("game_id")
    if value is None:
        fixture = record.get("fixture")
        if isinstance(fixture, dict):
            value = fixture.get("id")
    if value is None or value == "":
        return None
    return str(value)


def _side_value(record: Dict[str, Any], side: str, kind: str) -> Optional[str]:
    key = f"{side}_{kind}"
    if record.get(key) is not None and str(record.get(key)).strip():
        return str(record.get(key)).strip()
    teams = record.get("teams")
    if isinstance(teams, dict):
        team = teams.get(side)
        if isinstance(team, dict) and team.get(kind) is not None:
            return str(team.get(kind)).strip()
    return None


def _normalized_name(record: Dict[str, Any], side: str) -> str:
    value = _side_value(record, side, "team") or _side_value(record, side, "name") or ""
    try:
        import team_identity

        return team_identity.normalize_team_name(value)
    except Exception:
        return " ".join(str(value).lower().split())


def canonical_teams(record: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Only verified canonical ids. A provider id is never a canonical id."""
    home = record.get("canonical_home_id")
    away = record.get("canonical_away_id")
    home = str(home) if home is not None and str(home).strip() else None
    away = str(away) if away is not None and str(away).strip() else None
    return home, away


def _scores(record: Dict[str, Any], sport: str) -> Tuple[Optional[int], Optional[int]]:
    if sport == "basketball":
        home, away = record.get("home_points"), record.get("away_points")
    else:
        home, away = record.get("home_goals"), record.get("away_goals")
    try:
        return (
            int(home) if home is not None and not isinstance(home, bool) else None,
            int(away) if away is not None and not isinstance(away, bool) else None,
        )
    except (TypeError, ValueError):
        return None, None


def logical_fixture_key(record: Dict[str, Any], sport: str = "football") -> Optional[Tuple[Any, ...]]:
    """The resolved logical identity, or ``None`` when an id is missing.

    A name-only record deliberately has no logical key. It stays unresolved and
    is counted, never merged by name similarity.
    """
    home, away = canonical_teams(record)
    competition = competition_of(record)
    kickoff = kickoff_of(record)
    if not home or not away or home == away or not competition or not kickoff:
        return None
    return (str(sport), competition, kickoff, min(home, away), max(home, away))


def model_eligibility(record: Dict[str, Any], sport: str = "football") -> str:
    """One eligibility rule for every model-fit and prediction entry point.

    Football requires both verified canonical team ids. A provider id or a
    display name is never accepted as a canonical identity, so a name-only row
    is reported as ``UNRESOLVED`` and cannot reach a fitted parameter.

    Basketball keeps its existing final-score semantics: a stored team key is
    enough, because basketball historical rows carry provider team ids and have
    no canonical identity step in this pipeline.
    """
    status = str(record.get("identity_status") or "").strip().upper()
    if status == "QUARANTINED":
        return "QUARANTINED"
    if str(sport).lower() == "basketball":
        # Basketball now uses the same canonical identity contract as football.
        # A provider team id or display name is never a fitting key; the row
        # must carry a verified canonical id (resolved from team_identities,
        # including the scoped espn_nba -> espn_url alias). Rows without one
        # stay UNRESOLVED and cannot reach a fitted parameter or a prediction.
        home, away = canonical_teams(record)
        if not home or not away or home == away:
            return "UNRESOLVED"
        return "ELIGIBLE"
    home, away = canonical_teams(record)
    if not home or not away or home == away:
        return "UNRESOLVED"
    return "ELIGIBLE"


def is_model_eligible(record: Dict[str, Any], sport: str = "football") -> bool:
    """True only when the row has the identity the fitted model may use."""
    return model_eligibility(record, sport) == "ELIGIBLE"


def identity_status(record: Dict[str, Any]) -> str:
    home, away = canonical_teams(record)
    if not home or not away or home == away:
        return "UNRESOLVED"
    if not competition_of(record) or not kickoff_of(record):
        return "UNRESOLVED"
    return "RESOLVED"


def _stable_text(record: Dict[str, Any]) -> str:
    try:
        return json.dumps(record, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(record)


def _source_record(record: Dict[str, Any], sport: str) -> Dict[str, Any]:
    home, away = _scores(record, sport)
    stable = {
        key: value
        for key, value in record.items()
        if key not in ("source_records", "source_provenance", "identity_status", "identity_conflict")
    }
    return {
        "source": _source_of(record) or None,
        "fixture_id": _fixture_id_of(record),
        "provider": _source_of(record) or None,
        "kickoff": kickoff_of(record),
        "home_team": _side_value(record, "home", "team") or _normalized_name(record, "home"),
        "away_team": _side_value(record, "away", "team") or _normalized_name(record, "away"),
        "canonical_home_id": canonical_teams(record)[0],
        "canonical_away_id": canonical_teams(record)[1],
        "home_score": home,
        "away_score": away,
        "raw_sha256": hashlib.sha256(_stable_text(stable).encode("utf-8")).hexdigest(),
    }


def _orientation(record: Dict[str, Any]) -> Tuple[str, str]:
    home, away = canonical_teams(record)
    return str(home), str(away)


def _oriented_scores(
    record: Dict[str, Any], reference: Tuple[str, str], sport: str
) -> Tuple[Optional[int], Optional[int]]:
    home_score, away_score = _scores(record, sport)
    home, away = _orientation(record)
    if (home, away) == (reference[1], reference[0]):
        return away_score, home_score
    return home_score, away_score


def _merge_source_records(primary: Dict[str, Any], extra: Dict[str, Any], sport: str) -> None:
    records = list(primary.get("source_records") or [])
    if not records:
        records.append(_source_record(primary, sport))
    records.extend(extra.get("source_records") or [_source_record(extra, sport)])
    # Stable, duplicate-free provenance list. The same source observation is
    # never recorded twice, so a retry cannot inflate the audit trail.
    unique: Dict[str, Dict[str, Any]] = {}
    for item in records:
        key = json.dumps(item, sort_keys=True, default=str)
        unique[key] = item
    primary["source_records"] = [unique[key] for key in sorted(unique)]
    provenance = dict(primary.get("source_provenance") or {})
    provenance.setdefault("source", _source_of(primary) or None)
    provenance.setdefault("fixture_id", _fixture_id_of(primary))
    provenance.setdefault("provider", _source_of(primary) or None)
    provenance["source_records"] = primary["source_records"]
    primary["source_provenance"] = provenance


def deduplicate_logical_fixtures(
    records: Iterable[Dict[str, Any]], sport: str = "football"
) -> Dict[str, Any]:
    """Collapse logical duplicates and quarantine ambiguous identity conflicts.

    Returns ``accepted`` rows, ``quarantined`` rows and explicit counts. Original
    source observations are retained under ``source_records`` on every accepted
    row. Nothing is deleted from the caller's input.
    """
    rows = [dict(record) for record in records if isinstance(record, dict)]
    counts = {
        "input_records": len(rows),
        "accepted": 0,
        "collapsed": 0,
        "quarantined": 0,
        "unresolved": 0,
        "exact_duplicates": 0,
    }
    quarantined: List[Dict[str, Any]] = []

    ordered = sorted(
        rows,
        key=lambda r: (
            kickoff_of(r),
            competition_of(r),
            _orientation(r),
            _source_of(r),
            _fixture_id_of(r) or "",
            _stable_text(r),
        ),
    )

    # Exact source-record duplicates are collapsed before logical identity. This
    # handles a provider page returned twice without claiming two real fixtures.
    exact: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    unique_rows: List[Dict[str, Any]] = []
    for record in ordered:
        key = (
            _source_of(record),
            _fixture_id_of(record),
            kickoff_of(record),
            _orientation(record),
        )
        if _source_of(record) and _fixture_id_of(record) and key in exact:
            counts["exact_duplicates"] += 1
            counts["collapsed"] += 1
            _merge_source_records(exact[key], record, sport)
            continue
        if _source_of(record) and _fixture_id_of(record):
            exact[key] = record
        unique_rows.append(record)

    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    unresolved: List[Dict[str, Any]] = []
    for record in unique_rows:
        key = logical_fixture_key(record, sport)
        if key is None:
            record["identity_status"] = "UNRESOLVED"
            unresolved.append(record)
            continue
        groups.setdefault(key, []).append(record)

    # A team cannot play two different fixtures at the same instant in the same
    # competition. If it appears in more than one resolved key, the identity of
    # every group involved is ambiguous: quarantine, never merge.
    team_to_keys: Dict[Tuple[str, str, str, str], set] = {}
    for key, group in groups.items():
        for team in (key[3], key[4]):
            team_to_keys.setdefault((key[0], key[1], key[2], team), set()).add(key)
    ambiguous_keys = {
        key
        for keys in team_to_keys.values()
        if len(keys) > 1
        for key in keys
    }

    accepted: List[Dict[str, Any]] = []
    for key, group in sorted(groups.items(), key=lambda item: (item[0][2], item[0][1], item[0][3], item[0][4])):
        if key in ambiguous_keys:
            counts["quarantined"] += len(group)
            for record in group:
                item = dict(record)
                item["identity_status"] = "QUARANTINED"
                item["identity_conflict"] = "SAME_INSTANT_TEAM_COLLISION"
                quarantined.append(item)
            continue

        group = sorted(
            group,
            key=lambda r: (
                _source_of(r),
                _fixture_id_of(r) or "",
                _orientation(r),
                _stable_text(r),
            ),
        )
        primary = dict(group[0])
        primary["source_records"] = list(primary.get("source_records") or [_source_record(primary, sport)])
        primary["logical_fixture_key"] = "|".join(str(part) for part in key)
        primary["identity_status"] = "RESOLVED"
        primary["identity_policy_version"] = LOGICAL_IDENTITY_POLICY_VERSION

        reference = _orientation(primary)
        reference_scores = _scores(primary, sport)
        conflicting = False
        for record in group[1:]:
            oriented = _oriented_scores(record, reference, sport)
            if (
                reference_scores[0] is not None
                and reference_scores[1] is not None
                and oriented[0] is not None
                and oriented[1] is not None
                and oriented != reference_scores
            ):
                conflicting = True
            _merge_source_records(primary, record, sport)

        primary.setdefault("source_provenance", {})
        primary["source_provenance"].setdefault("source", _source_of(primary) or None)
        primary["source_provenance"].setdefault("fixture_id", _fixture_id_of(primary))
        primary["source_provenance"].setdefault("provider", _source_of(primary) or None)
        primary["source_provenance"]["source_records"] = primary["source_records"]

        if conflicting:
            counts["quarantined"] += len(group)
            item = dict(primary)
            item["identity_status"] = "QUARANTINED"
            item["identity_conflict"] = "CONFLICTING_SCORES"
            quarantined.append(item)
            continue

        counts["accepted"] += 1
        if len(group) > 1:
            counts["collapsed"] += len(group) - 1
        accepted.append(primary)

    for record in unresolved:
        counts["unresolved"] += 1
        item = dict(record)
        item["source_records"] = list(record.get("source_records") or [_source_record(record, sport)])
        item["source_provenance"] = {
            "source": _source_of(record) or None,
            "fixture_id": _fixture_id_of(record),
            "provider": _source_of(record) or None,
            "source_records": item["source_records"],
        }
        item["identity_policy_version"] = LOGICAL_IDENTITY_POLICY_VERSION
        accepted.append(item)

    counts["accepted"] = len(accepted)
    return {
        "sport": sport,
        "policy_version": LOGICAL_IDENTITY_POLICY_VERSION,
        "accepted": accepted,
        "quarantined": quarantined,
        "counts": counts,
    }


def football_canonical_gap_report(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Read-only counts of football identity coverage gaps.

    Never mutates input and never assigns an identity. Used to make the 98
    missing-canonical / 562 missing-provider-id gaps auditable without a
    production write.
    """
    counts = {
        "input_rows": 0,
        "missing_canonical_home": 0,
        "missing_canonical_away": 0,
        "missing_provider_home": 0,
        "missing_provider_away": 0,
        "unresolved": 0,
        "quarantined": 0,
    }
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        counts["input_rows"] += 1
        home, away = canonical_teams(row)
        if not home:
            counts["missing_canonical_home"] += 1
        if not away:
            counts["missing_canonical_away"] += 1
        ph = row.get("home_team_id")
        pa = row.get("away_team_id")
        if ph is None or str(ph).strip() == "":
            counts["missing_provider_home"] += 1
        if pa is None or str(pa).strip() == "":
            counts["missing_provider_away"] += 1
        status = model_eligibility(row, "football")
        if status == "UNRESOLVED":
            counts["unresolved"] += 1
        elif status == "QUARANTINED":
            counts["quarantined"] += 1
    return counts


def basketball_cross_source_duplicates(
    rows: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Detect (report only) potential cross-source basketball duplicates.

    Groups rows sharing competition, UTC kickoff, provider team keys and final
    score. Only groups spanning more than one source are reported. No rows are
    merged, modified or removed; canonical identity is still required before any
    merge. This is a diagnostic, not a deduplication decision.
    """
    from collections import defaultdict

    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = defaultdict(list)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        competition = competition_of(row)
        kickoff = kickoff_of(row)
        home = row.get("home_team_id")
        if home is None:
            home = row.get("home_team")
        if home is None:
            home = row.get("home")
        away = row.get("away_team_id")
        if away is None:
            away = row.get("away_team")
        if away is None:
            away = row.get("away")
        if competition == "" or kickoff == "" or home is None or away is None:
            continue
        home_s = str(home).strip()
        away_s = str(away).strip()
        if not home_s or not away_s or home_s == away_s:
            continue
        hs = row.get("home_points")
        if hs is None:
            hs = row.get("home_score")
        as_ = row.get("away_points")
        if as_ is None:
            as_ = row.get("away_score")
        # Normalize the unordered team pair and orient the score pair to the
        # same canonical team ordering, so a reversed home/away representation
        # of the same fixture yields the same diagnostic key.
        if home_s <= away_s:
            first_team, second_team = home_s, away_s
            first_score, second_score = hs, as_
        else:
            first_team, second_team = away_s, home_s
            first_score, second_score = as_, hs
        key = (
            competition,
            kickoff,
            first_team,
            second_team,
            first_score,
            second_score,
        )
        groups[key].append(row)

    result: List[Dict[str, Any]] = []
    for key, members in groups.items():
        sources = {_source_of(r) for r in members}
        if len(members) > 1 and len(sources) > 1:
            result.append(
                {
                    "key": key,
                    "sources": sorted(s for s in sources if s),
                    "row_count": len(members),
                }
            )
    result.sort(key=lambda item: (str(item["key"][0]), str(item["key"][1])))
    return result


BASKETBALL_PHASE_POLICY_VERSION = "basketball-phase-policy-v1"
BASKETBALL_PRIMARY_PHASES = frozenset({"regular_season", "postseason"})
BASKETBALL_PLAY_IN_PHASE = "play_in"
BASKETBALL_EXCLUDED_PHASES = frozenset({"preseason", "all_star"})

_BASKETBALL_PHASE_LABELS = {
    "regular_season": "regular_season",
    "regular": "regular_season",
    "regularseason": "regular_season",
    "preseason": "preseason",
    "pre_season": "preseason",
    "playoffs": "postseason",
    "postseason": "postseason",
    "post_season": "postseason",
    "play_in": "play_in",
    "playin": "play_in",
    "all_star": "all_star",
    "allstar": "all_star",
}

_ESPN_SEASON_TYPE_ID_TO_PHASE = {
    1: "preseason",
    2: "regular_season",
    3: "postseason",
    4: "all_star",
    5: "play_in",
}


def _decode_raw_payload(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return None
    if isinstance(value, str):
        try:
            import json

            decoded = json.loads(value)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _normalize_phase_value(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _ESPN_SEASON_TYPE_ID_TO_PHASE.get(value)
    if not isinstance(value, str):
        try:
            iv = int(value)
        except (TypeError, ValueError):
            iv = None
        if iv is not None:
            return _ESPN_SEASON_TYPE_ID_TO_PHASE.get(iv)
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.lower().replace("-", "_").replace(" ", "_")
    mapped = _BASKETBALL_PHASE_LABELS.get(normalized)
    if mapped:
        return mapped
    if " - " in text:
        suffix = text.rsplit(" - ", 1)[-1].strip().lower().replace("-", "_").replace(" ", "_")
        mapped = _BASKETBALL_PHASE_LABELS.get(suffix)
        if mapped:
            return mapped
    if normalized in ("regular_season", "regular", "preseason", "postseason", "play_in", "all_star"):
        return normalized
    return None


def basketball_phase_of(record, raw_payload=None):
    """Return the provider-native basketball phase of a record, or None.

    Fail closed: a missing or unrecognised phase is None, never a regular-season
    assumption. Phase is never inferred from date, team name or season.
    """
    if not isinstance(record, dict):
        record = {}
    candidates = []
    prov = record.get("provider_provenance")
    if isinstance(prov, dict):
        for key in ("season_type", "stage", "game_type", "season_stage"):
            candidates.append(prov.get(key))
        if prov.get("season_type_id") is not None:
            candidates.append(prov.get("season_type_id"))
    for key in ("season_type", "stage", "game_type", "season_stage"):
        candidates.append(record.get(key))
    if raw_payload is None:
        raw_payload = _decode_raw_payload(record.get("raw_json"))
    if isinstance(raw_payload, dict):
        prov2 = raw_payload.get("provider_provenance")
        if isinstance(prov2, dict):
            for key in ("season_type", "stage", "game_type", "season_stage"):
                candidates.append(prov2.get(key))
            if prov2.get("season_type_id") is not None:
                candidates.append(prov2.get("season_type_id"))
        for key in ("season_type", "stage", "game_type", "season_stage", "season_type_id"):
            candidates.append(raw_payload.get(key))
    for raw in candidates:
        phase = _normalize_phase_value(raw)
        if phase is not None:
            return phase
    return None


def basketball_phase_eligible_for_primary(phase):
    """Whether a phase is in the primary model allow-list."""
    return phase in BASKETBALL_PRIMARY_PHASES


def basketball_phase_reason(phase):
    """Reason code for a phase's exclusion from the primary model, or None."""
    if phase is None:
        return "phase_missing"
    if phase in BASKETBALL_PRIMARY_PHASES:
        return None
    if phase == BASKETBALL_PLAY_IN_PHASE:
        return "phase_play_in_excluded_pending_evaluation"
    if phase in BASKETBALL_EXCLUDED_PHASES:
        return f"phase_{phase}_excluded"
    return "phase_unknown_excluded"




__all__ = [
    "LOGICAL_IDENTITY_POLICY_VERSION",
    "MODEL_ELIGIBILITY_POLICY_VERSION",
    "model_eligibility",
    "is_model_eligible",
    "normalize_kickoff",
    "logical_fixture_key",
    "identity_status",
    "deduplicate_logical_fixtures",
    "football_canonical_gap_report",
    "basketball_cross_source_duplicates",
    "BASKETBALL_PHASE_POLICY_VERSION",
    "BASKETBALL_PRIMARY_PHASES",
    "BASKETBALL_PLAY_IN_PHASE",
    "BASKETBALL_EXCLUDED_PHASES",
    "basketball_phase_of",
    "basketball_phase_eligible_for_primary",
    "basketball_phase_reason",
]
