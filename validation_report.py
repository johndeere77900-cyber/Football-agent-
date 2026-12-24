"""Chronological validation/holdout report for the trained prediction models.

Reads completed historical rows from the configured database (read-only), freezes
a point-in-time dataset, fits on the earliest period, and reports three cohorts
SEPARATELY:

* ``validation`` - the selection period. This is the only period model choice
  may look at.
* ``holdout``    - the final, untouched evaluation period. It is scored once and
  never feeds selection, so it cannot be tuned against.
* ``train``      - reported only for context; it is not evidence of accuracy.

The equal-strength baseline is scored on the same two periods as the candidate,
and the active production artefact (the incumbent) is re-scored on the same rows
so candidate-versus-incumbent is a like-for-like comparison.

Nothing is written to the database: this is a read-only report.

Usage:
    python validation_report.py [--cutoff ISO8601] [--out path.json]

A sport or cohort without enough settled rows reports ``INSUFFICIENT_DATA``
instead of a headline accuracy figure.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from typing import Any, Dict, List, Optional, Sequence

import model_training as mt
import fixture_identity
import historical_target_policy

# Football and basketball terminal statuses. A fixture that was postponed,
# abandoned or suspended is never evidence of predictive accuracy.
TERMINAL_STATUS = {
    "football": {"FT", "AET", "PEN"},
    "basketball": {"FT", "AOT"},
}

_SQL = {
    "football": (
        "SELECT fixture_id, league_id, season, kickoff_at, status_short, home_team,"
        " away_team, home_goals, away_goals, canonical_home_id, canonical_away_id, source"
        " FROM historical_fixtures WHERE kickoff_at < %s ORDER BY kickoff_at"
    ),
    "basketball": (
        "SELECT game_id, league_id, season, game_date, status_short, home_team,"
        " away_team, home_points, away_points, home_team_id, away_team_id, source"
        " FROM historical_basketball_games WHERE game_date < %s ORDER BY game_date"
    ),
}
_FIELDS = {
    "football": [
        "fixture_id", "league_id", "season", "kickoff_at", "status_short", "home_team",
        "away_team", "home_goals", "away_goals", "canonical_home_id", "canonical_away_id",
        "source",
    ],
    "basketball": [
        "game_id", "league_id", "season", "game_date", "status_short", "home_team",
        "away_team", "home_points", "away_points", "home_team_id", "away_team_id", "source",
    ],
}


_RAW_SQL = {
    "football": (
        "SELECT source, fixture_id, raw_json FROM historical_fixtures"
        " WHERE kickoff_at < %s ORDER BY kickoff_at"
    ),
    "basketball": (
        "SELECT source, game_id, raw_json FROM historical_basketball_games"
        " WHERE game_date < %s ORDER BY game_date"
    ),
}


def load_raw_rows(sport: str, cutoff: str) -> Dict[Any, Dict[str, Any]]:
    """Read the stored provider payload per fixture, keyed by ``(source, id)``.

    The frozen training dataset keeps only a final score. Some markets need the
    provider's score breakdown (regulation versus extra time), which lives in
    the original payload, so this read is kept separate and read-only.
    """
    import json

    conn, db_type = mt._connect()
    try:
        if db_type == "postgres":
            with contextlib.closing(conn.cursor()) as cur:
                conn.read_only = True
                cur.execute(_RAW_SQL[sport], (str(cutoff),))
                rows = cur.fetchall()
        else:
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute(_RAW_SQL[sport].replace("%s", "?"), (str(cutoff),))
                rows = cur.fetchall()
    finally:
        conn.close()
    payloads: Dict[Any, Dict[str, Any]] = {}
    for source, fixture_id, raw in rows:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        if isinstance(raw, dict):
            payloads[(str(source or ""), str(fixture_id))] = raw
    return payloads


def load_rows(sport: str, cutoff: str) -> List[Dict[str, Any]]:
    """Read completed historical rows strictly before ``cutoff`` (read-only)."""
    conn, db_type = mt._connect()
    try:
        if db_type == "postgres":
            with contextlib.closing(conn.cursor()) as cur:
                conn.read_only = True
                cur.execute(_SQL[sport], (str(cutoff),))
                rows = cur.fetchall()
        else:
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute(_SQL[sport].replace("%s", "?"), (str(cutoff),))
                rows = cur.fetchall()
    finally:
        conn.close()
    result = [dict(zip(_FIELDS[sport], row)) for row in rows]
    if sport == "basketball":
        for record in result:
            if record.get("canonical_home_id") is None:
                record["canonical_home_id"] = mt._resolve_basketball_canonical(
                    record, "home"
                )
            if record.get("canonical_away_id") is None:
                record["canonical_away_id"] = mt._resolve_basketball_canonical(
                    record, "away"
                )
    return result


def terminal_only(sport: str, rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep only fixtures carrying a terminal status for that sport."""
    allowed = TERMINAL_STATUS[sport]
    return [
        row
        for row in rows
        if str(row.get("status_short") or "").strip().upper() in allowed
    ]


def baseline_params(sport: str, train_rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Equal-strength baseline: league base rates only, every team at 1.0."""
    teams = sorted({r["home"] for r in train_rows} | {r["away"] for r in train_rows})
    params: Dict[str, Any] = {
        "attack": {t: 1.0 for t in teams},
        "defence": {t: 1.0 for t in teams},
        "offence": {t: 1.0 for t in teams},
        "team_matches": {t: 10 ** 6 for t in teams},
        "teams_seen": len(teams),
    }
    if not train_rows:
        return params
    if sport == "basketball":
        _baseline_evidence = mt._basketball_baseline_oof_evidence(train_rows, None)
    if sport == "football":
        params.update(
            kind="football_poisson_strengths",
            # The baseline is constructed from regulation scores here, so it
            # declares the same verified provenance a fitted model must carry.
            training_target="regulation",
            target_policy_version=historical_target_policy.TARGET_POLICY_VERSION,
            model_eligibility_policy_version=(
                fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
            ),
            league_home_goals=sum(r["home_score"] for r in train_rows) / len(train_rows),
            league_away_goals=sum(r["away_score"] for r in train_rows) / len(train_rows),
        )
    else:
        params.update(
            kind="basketball_offence_defence",
            league_average_points=(
                sum(r["home_score"] + r["away_score"] for r in train_rows) / (2 * len(train_rows))
            ),
            home_edge=sum(r["home_score"] - r["away_score"] for r in train_rows) / len(train_rows),
            margin_std_dev=_baseline_evidence["sigma"],
            uncertainty_estimator_version="basketball-baseline-equal-strength-oof",
            uncertainty_method="chronological-expanding-oof-equal-strength",
            uncertainty_sample_count=_baseline_evidence["uncertainty_sample_count"],
            uncertainty_training_cutoff=_baseline_evidence["uncertainty_training_cutoff"],
            oof_fold_count=_baseline_evidence["oof_fold_count"],
        )
    return params


def _summarise(
    params: Dict[str, Any], sport: str, rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    return mt.primary_pick_report(params, sport, rows, target=0.70, min_samples=500)


def _cohort(
    params: Optional[Dict[str, Any]], sport: str, rows: Sequence[Dict[str, Any]], label: str
) -> Dict[str, Any]:
    if params is None:
        return {"cohort": label, "status": "INSUFFICIENT_DATA", "reason": "no fitted parameters"}
    if not rows:
        return {"cohort": label, "status": "INSUFFICIENT_DATA", "reason": "no settled rows"}
    report = _summarise(params, sport, rows)
    report["cohort"] = label
    if report.get("status") == "insufficient_sample":
        report["status"] = "INSUFFICIENT_DATA"
    return report


def evaluate_sport(
    sport: str, cutoff: str, settings: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    settings = mt._settings(settings)
    raw = load_rows(sport, cutoff)
    # Terminal statuses are applied to the source rows, because a frozen dataset
    # row carries the score but no longer carries the provider's status code.
    settled = terminal_only(sport, raw)
    dataset = mt.build_dataset(sport, settled, cutoff, raw_rows=load_raw_rows(sport, cutoff))
    eligible_rows, excluded_identity = mt.model_eligible_rows(dataset["rows"], sport)
    split = mt.chronological_split(dataset, settings)
    eligibility = {
        **(dataset.get("eligibility") or {}),
        "identity_eligible_rows_for_model": len(eligible_rows),
        "excluded_ineligible_identity": (
            excluded_identity["unresolved_identity"]
            + excluded_identity["quarantined_identity"]
        ),
    }

    if len(split["train"]) < int(settings["min_train_samples"]):
        return {
            "sport": sport,
            "cutoff": cutoff,
            "status": "INSUFFICIENT_DATA",
            "rows_read": len(raw),
            "settled_rows": len(settled),
            "rejected": dataset["rejected"],
            "eligibility": eligibility,
            "split": {k: len(v) for k, v in split.items()},
        }

    fit = mt.fit_football_model if sport == "football" else mt.fit_basketball_model
    candidate = fit(split["train"], settings)
    baseline = baseline_params(sport, split["train"])
    incumbent = mt.active_artifact(sport)

    entry: Dict[str, Any] = {
        "sport": sport,
        "cutoff": cutoff,
        "status": "EVALUATED",
        "rows_read": len(raw),
        "settled_rows": len(settled),
        "rejected": dataset["rejected"],
        "eligibility": eligibility,
        "model_eligibility_policy_version": dataset.get(
            "model_eligibility_policy_version"
        ),
        "training_target": "regulation" if sport == "football" else "final",
        "split": {k: len(v) for k, v in split.items()},
        "date_range": [dataset["rows"][0]["kickoff"], dataset["rows"][-1]["kickoff"]]
        if dataset["rows"]
        else None,
        "dataset_fingerprint": mt.fingerprint_for(
            dataset, "regulation" if sport == "football" else "final"
        ),
        "dataset_fingerprints": dataset.get("fingerprints"),
        "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
        "primary_market": "match_result_1x2" if sport == "football" else "moneyline",
        "candidate_params_summary": {
            key: candidate[key]
            for key in (
                "league_home_goals",
                "league_away_goals",
                "league_average_points",
                "home_edge",
                "margin_std_dev",
                "half_life_days",
                "teams_seen",
            )
            if key in candidate
        },
        # Selection period and untouched final period are reported separately and
        # never blended into one headline figure.
        "validation": _cohort(candidate, sport, split["validation"], "validation"),
        "holdout": _cohort(candidate, sport, split["holdout"], "holdout"),
        "baseline_validation": _cohort(baseline, sport, split["validation"], "baseline_validation"),
        "baseline_holdout": _cohort(baseline, sport, split["holdout"], "baseline_holdout"),
        "incumbent": None,
    }

    if incumbent and isinstance(incumbent.get("params"), dict):
        verification = mt.artifact_verification(incumbent)
        entry["incumbent"] = {
            "version": incumbent.get("version"),
            "training_cutoff": incumbent.get("training_cutoff"),
            "dataset_fingerprint": incumbent.get("dataset_fingerprint"),
            # A legacy artefact without verified target provenance scores no
            # samples and is reported as unverified, never as a valid incumbent.
            "artifact_verified": verification["verified"],
            "incumbent_training_target": verification["training_target"],
            "verification_reasons": verification["reasons"],
            "validation": _cohort(
                incumbent["params"], sport, split["validation"], "incumbent_validation"
            ),
            "holdout": _cohort(incumbent["params"], sport, split["holdout"], "incumbent_holdout"),
        }
        decision = mt.compare_candidate(entry["validation"], entry["incumbent"]["validation"], settings)
        entry["candidate_vs_incumbent"] = {
            **decision,
            "basis": "validation period only, identical fixtures",
        }
    else:
        entry["candidate_vs_incumbent"] = {"promote": False, "decision": "no_incumbent"}

    # Per-competition slices for both periods, so a strong overall figure cannot
    # hide a weak competition or vice versa.
    for cohort in ("validation", "holdout"):
        rows = split[cohort]
        entry[f"{cohort}_by_competition"] = {
            str(league): mt._pick_metrics(candidate, sport, subset)
            for league, subset in sorted(_group(rows, "league_id").items())
        }
    return entry


def _group(rows: Sequence[Dict[str, Any]], key: str) -> Dict[Any, List[Dict[str, Any]]]:
    grouped: Dict[Any, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row.get(key), []).append(row)
    return grouped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cutoff", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    cutoff = args.cutoff or mt._now()
    report = {"cutoff": cutoff, "sports": {}}
    for sport in (mt.FOOTBALL, mt.BASKETBALL):
        report["sports"][sport] = evaluate_sport(sport, cutoff)
    text = json.dumps(report, indent=1, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)


if __name__ == "__main__":
    main()
