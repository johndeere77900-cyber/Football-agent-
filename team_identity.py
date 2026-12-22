"""
Canonical Team Identity Resolution Layer.

Provides deterministic team identity matching across providers (api_football, football_data_org, soccerdata, etc.)
without assuming provider numeric IDs are interchangeable or using unsafe fuzzy matching.

Resolution Priority:
1. Existing explicit provider mapping in persistent storage (`team_identities`).
2. Exact normalized team name (+ optional competition context `league_id`).
3. Explicit configured canonical alias match (`config.CANONICAL_TEAM_ALIASES`).
4. National team suffix normalization (e.g., 'Nigeria National Team' -> 'Nigeria').
5. Safe normalized name match (strip FC/CF/BSC noise words within same league_id).
6. Fail closed (return None) when ambiguous or unmapped.
"""

import logging
import re
import unicodedata
import config
import storage

logger = logging.getLogger(__name__)


def normalize_team_name(name: str) -> str:
    """
    Normalize team name for deterministic comparison.

    Performs:
    - Unicode normalization (NFD / strip accents)
    - Lowercase conversion
    - Ampersand expansion ('&' -> 'and')
    - Punctuation removal
    - General noise word / 'FC' / 'CF' / 'AFC' suffix stripping
    - Whitespace collapse
    """
    if not isinstance(name, str) or not name.strip():
        return ""

    # NFD decomposition to separate base letters and diacritics
    nfkd = unicodedata.normalize("NFKD", name)
    no_accents = "".join([c for c in nfkd if not unicodedata.combining(c)])

    # Lowercase, expand ampersands to 'and', replace underscores with space
    text = no_accents.lower().replace("_", " ").replace("&", " and ")

    # Replace remaining punctuation / non-alphanumeric with space
    text = re.sub(r"[^\w\s]", " ", text)

    # Strip noise tokens like 'fc', 'cf', 'afc', 'club'
    tokens = text.split()
    noise_tokens = {"fc", "cf", "afc", "sc", "club"}
    filtered = [t for t in tokens if t not in noise_tokens]
    if not filtered:
        filtered = tokens
    return " ".join(filtered)


def sanitize_canonical_slug(name: str) -> str:
    """Generate a clean slug identifier from team name."""
    norm = normalize_team_name(name)
    if not norm:
        return "unknown"
    return re.sub(r"\s+", "_", norm)


def safe_stripped_team_name(name: str) -> str:
    """
    Strip common noise tokens (fc, cf, bsc, afc, sv, sc) from normalized team name.
    Only used within strict competition context (same league_id).
    """
    norm = normalize_team_name(name)
    if not norm:
        return ""

    tokens = norm.split()
    noise_tokens = {"fc", "cf", "bsc", "afc", "sv", "sc", "fk", "sk", "cd", "ud", "rcd", "rc", "as", "ss", "us"}
    filtered = [t for t in tokens if t not in noise_tokens]
    if not filtered:
        return norm
    return " ".join(filtered)


INVALID_IDENTITY_PROVIDERS = {"mixed", "reconciled", "unknown"}


def _is_espn_provider(provider: str) -> bool:
    """True when the provider is an ESPN source.

    ESPN is an enrichment/acquisition source, not a trusted historical identity
    bootstrap source. It may reuse already verified identities and aliases, but
    it must never mint new canonical team identities.
    """
    return "espn" in str(provider or "").strip().lower()

# A discovery pass resolves both participants of every fixture, and the same
# club appears in several fixtures and on several days. Rebuilding the alias map
# and re-querying the database for a name that was already resolved is pure
# repeated work, so both are memoised for the duration of one resolution scope.
_ALIAS_MAP_CACHE: dict = {}
_RESOLUTION_CACHE: dict = {}

# Every storage helper opens its own database connection (measured at ~660 ms
# against production Neon from the CI runner), so resolving two names per fixture
# one query at a time is what turned a 277-fixture discovery pass into a
# 24-minute job. Inside a resolution scope the whole identity table for a sport
# is therefore read once and indexed in memory; each team then costs zero round
# trips. Outside a scope nothing is cached and the original per-call reads are
# used unchanged.
_IDENTITY_INDEX: dict = {}
_SCOPE_ACTIVE = False


def begin_resolution_scope() -> None:
    """Start a bounded resolution scope (one discovery run, one request).

    Clears memoised resolutions so a long-lived process never answers from a
    mapping that was changed in the database since the previous scope.
    """
    global _SCOPE_ACTIVE
    _SCOPE_ACTIVE = True
    _RESOLUTION_CACHE.clear()
    _ALIAS_MAP_CACHE.clear()
    _IDENTITY_INDEX.clear()


def end_resolution_scope() -> None:
    """Release everything memoised inside the current scope."""
    global _SCOPE_ACTIVE
    _SCOPE_ACTIVE = False
    _RESOLUTION_CACHE.clear()
    _ALIAS_MAP_CACHE.clear()
    _IDENTITY_INDEX.clear()


def _identity_index(sport: str):
    """All stored mappings for one sport, indexed once per scope.

    Returns ``None`` when no scope is active or the table cannot be read; the
    caller then falls back to the original per-lookup storage reads, so a
    failure here can never change a resolution decision.
    """
    if not _SCOPE_ACTIVE:
        return None
    if sport in _IDENTITY_INDEX:
        return _IDENTITY_INDEX[sport]
    try:
        rows = storage.list_team_identities(sport)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Identity index unavailable: %s", exc)
        _IDENTITY_INDEX[sport] = None
        return None
    by_provider: dict = {}
    by_name: dict = {}
    for row in rows:
        by_provider.setdefault(
            (row.get("provider"), str(row.get("provider_team_id"))), row
        )
        by_name.setdefault(
            (row.get("normalized_name"), row.get("league_id")), []
        ).append(row)
    index = {"provider": by_provider, "names": by_name}
    _IDENTITY_INDEX[sport] = index
    return index


def _stored_provider_row(sport: str, provider: str, provider_team_id: str):
    index = _identity_index(sport)
    if index is None:
        return storage.get_team_identity_by_provider(sport, provider, provider_team_id)
    return index["provider"].get((provider, str(provider_team_id)))


def _stored_name_rows(sport: str, normalized_name: str, league_id=None):
    index = _identity_index(sport)
    if index is None:
        return storage.get_team_identities_by_normalized_name(
            sport, normalized_name, league_id
        )
    if league_id:
        return list(index["names"].get((normalized_name, league_id), []))
    rows = []
    for (name, _league), entries in index["names"].items():
        if name == normalized_name:
            rows.extend(entries)
    return rows


def strip_national_team_words(name: str) -> str:
    """
    Strip national team suffix words (national team, football team, national, team)
    to reconcile variants like 'Nigeria National Team' -> 'Nigeria'.
    """
    norm = normalize_team_name(name)
    if not norm:
        return ""

    suffixes = [" national team", " football team", " national", " team"]
    for suff in suffixes:
        if norm.endswith(suff) and len(norm) > len(suff):
            norm = norm[:-len(suff)].strip()
            break
    return norm


def _get_sport_alias_map(sport: str) -> dict:
    """
    Select the sport-aware canonical team alias map from config.

    Verified historical aliases from the sports knowledge catalogue are merged
    with competition context. Config entries win on a key collision, preserving
    every explicitly managed alias and its canonical target. The merged map is
    memoised per sport inside a resolution scope: rebuilding it re-reads the
    whole catalogue, which is far more expensive than the lookup it serves.
    """
    s_clean = str(sport).strip().lower() if sport else "football"
    if s_clean in _ALIAS_MAP_CACHE:
        return _ALIAS_MAP_CACHE[s_clean]
    if s_clean == "basketball":
        aliases = dict(getattr(config, "BASKETBALL_CANONICAL_TEAM_ALIASES", {}) or {})
    else:
        aliases = dict(
            getattr(config, "FOOTBALL_CANONICAL_TEAM_ALIASES", getattr(config, "CANONICAL_TEAM_ALIASES", {})) or {}
        )

    try:
        import sports_knowledge

        for key, target in sports_knowledge.participant_alias_entries(s_clean).items():
            aliases.setdefault(key, target)
    except Exception:
        # A missing/corrupt optional edition file must not make historical
        # identity resolution unavailable; the config aliases remain usable.
        pass
    _ALIAS_MAP_CACHE[s_clean] = aliases
    return aliases


def resolve_canonical_team_id(
    raw_name: str,
    provider: str,
    provider_team_id: str | int,
    league_id: int = None,
    sport: str = "football",
    auto_register: bool = False,
) -> str | None:
    """Resolve a canonical team id, memoised inside the current scope.

    The memo is keyed by everything that can change the answer - sport, provider
    namespace, provider team id, normalised name, competition and whether a new
    mapping may be written - so a cached hit is the same decision the uncached
    resolver would take, including a cached failure (``None``).
    """
    key = (
        str(sport or "football").strip().lower(),
        str(provider or "").strip().lower(),
        None if provider_team_id is None else str(provider_team_id).strip(),
        normalize_team_name(raw_name) if isinstance(raw_name, str) else "",
        None if league_id is None else str(league_id),
        bool(auto_register),
    )
    if key in _RESOLUTION_CACHE:
        return _RESOLUTION_CACHE[key]
    resolved = _resolve_canonical_team_id(
        raw_name,
        provider,
        provider_team_id,
        league_id=league_id,
        sport=sport,
        auto_register=auto_register,
    )
    _RESOLUTION_CACHE[key] = resolved
    return resolved


def _resolve_canonical_team_id(
    raw_name: str,
    provider: str,
    provider_team_id: str | int,
    league_id: int = None,
    sport: str = "football",
    auto_register: bool = False,
) -> str | None:
    """
    Resolve canonical team identity deterministically. FAIL CLOSED if unresolved.

    Order:
    1. Check existing verified provider mapping in DB (`team_identities`).
       Validates canonical ID, sport, provider namespace, normalized incoming team name, and league context.
    2. Check exact normalized_name lookup in DB (`team_identities`).
    3. Check competition-aware alias in sport-aware alias map.
    4. Check national team variant matching ('Nigeria National Team' -> 'Nigeria').
    5. Check safe stripped name within same league_id context.
    6. If auto_register is True, generate a new canonical identity.
       Otherwise, if unresolved, FAIL CLOSED and return None.
    """
    provider = str(provider).strip().lower() if provider else ""
    if provider in INVALID_IDENTITY_PROVIDERS or not provider:
        return None

    p_team_id_str = None
    if provider_team_id is not None and str(provider_team_id).strip().lower() not in ("", "none", "nan"):
        p_team_id_str = str(provider_team_id).strip()

    raw_str = str(raw_name).strip() if (raw_name is not None and not isinstance(raw_name, bool)) else ""
    norm_name = normalize_team_name(raw_str) if raw_str else ""

    # Step 1: Check existing verified provider mapping in DB (only if provider team ID is present)
    if p_team_id_str:
        existing = _stored_provider_row(sport, provider, p_team_id_str)
        if existing and isinstance(existing, dict) and existing.get("canonical_id"):
            stored_norm = existing.get("normalized_name", "")
            stored_canonical = existing.get("canonical_id")
            stored_league = existing.get("league_id")

            if norm_name and norm_name != p_team_id_str:
                is_name_match = (
                    norm_name == stored_norm
                    or safe_stripped_team_name(raw_str) == safe_stripped_team_name(stored_norm)
                    or strip_national_team_words(raw_str) == strip_national_team_words(stored_norm)
                )

                if not is_name_match:
                    alias_dict = _get_sport_alias_map(sport)
                    for alias_key, target_val in alias_dict.items():
                        target_cid = f"{sport}_team_{sanitize_canonical_slug(target_val)}"
                        if target_cid == stored_canonical:
                            if isinstance(alias_key, tuple) and len(alias_key) == 2:
                                k_name, k_league = alias_key
                                if normalize_team_name(str(k_name)) == norm_name and (league_id is None or k_league == league_id):
                                    is_name_match = True
                                    break
                            elif isinstance(alias_key, str):
                                if normalize_team_name(alias_key) == norm_name:
                                    is_name_match = True
                                    break

                context_conflict = (
                    league_id is not None
                    and stored_league is not None
                    and league_id != stored_league
                    and not is_name_match
                )

                if is_name_match and not context_conflict:
                    return stored_canonical
                elif not is_name_match:
                    # Name conflict against stored provider team ID -> FAIL CLOSED
                    return None
            else:
                return stored_canonical

    if not norm_name or norm_name == p_team_id_str:
        # If raw_name was empty or numeric equal to provider_team_id and no stored mapping exists, check if auto_register requested
        if auto_register and p_team_id_str and not _is_espn_provider(provider):
            canonical_id = f"{sport}_team_{league_id}_{p_team_id_str}" if league_id else f"{sport}_team_{p_team_id_str}"
            storage.save_team_identity(
                sport=sport,
                canonical_id=canonical_id,
                provider=provider,
                provider_team_id=p_team_id_str,
                normalized_name=p_team_id_str,
                display_name=f"Team {p_team_id_str}",
                league_id=league_id,
            )
            return canonical_id
        return None

    # Step 2: Exact normalized_name lookup in DB
    target_canonical_id = None
    clean_raw_name = raw_name.replace(f"{sport}_team_", "").replace("football_team_", "").replace("basketball_team_", "") if isinstance(raw_name, str) else ""
    clean_norm_name = normalize_team_name(clean_raw_name) if clean_raw_name else ""

    matches = _stored_name_rows(sport, norm_name, league_id)
    if not matches and clean_norm_name and clean_norm_name != norm_name:
        matches = _stored_name_rows(sport, clean_norm_name, league_id)

    if matches:
        candidate_ids = {m["canonical_id"] for m in matches}
        if len(candidate_ids) == 1:
            target_canonical_id = list(candidate_ids)[0]

    # Step 3: Competition-aware alias check in config
    if not target_canonical_id:
        alias_dict = _get_sport_alias_map(sport)
        canonical_alias = None
        for alias_key, target_val in alias_dict.items():
            if isinstance(alias_key, tuple) and len(alias_key) == 2:
                key_name, key_league = alias_key
                k_norm = normalize_team_name(str(key_name))
                if (k_norm == norm_name or (clean_norm_name and k_norm == clean_norm_name)) and (league_id is None or key_league == league_id):
                    canonical_alias = target_val
                    break
            elif isinstance(alias_key, str):
                k_norm = normalize_team_name(alias_key)
                if k_norm == norm_name or (clean_norm_name and k_norm == clean_norm_name):
                    canonical_alias = target_val
                    break

        if canonical_alias:
            target_canonical_id = f"{sport}_team_{sanitize_canonical_slug(canonical_alias)}"

    # Step 3b: Durable alias registry (`team_aliases`).
    #
    # The registry holds aliases that are not a provider id/name pair -- operator
    # spellings, abbreviations and transliterations -- with sport, competition,
    # source and verification status. A name-only alias can therefore be audited
    # in one place instead of living only in a hardcoded dictionary. An
    # unavailable or ambiguous registry fails closed exactly like an unknown
    # name, and a storage error never takes the resolver down.
    if not target_canonical_id:
        try:
            import team_alias_knowledge

            target_canonical_id = team_alias_knowledge.resolve_alias(sport, raw_str, league_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Alias registry lookup unavailable: %s", exc)
            target_canonical_id = None

    # Step 4: National team suffix stripping check (e.g. 'Nigeria National Team' -> 'Nigeria')
    if not target_canonical_id:
        national_stripped = strip_national_team_words(raw_name)
        if national_stripped and national_stripped != norm_name:
            nat_matches = _stored_name_rows(sport, national_stripped, None)
            if nat_matches:
                candidate_ids = {m["canonical_id"] for m in nat_matches}
                if len(candidate_ids) == 1:
                    target_canonical_id = list(candidate_ids)[0]
            else:
                alias_dict = _get_sport_alias_map(sport)
                if national_stripped in alias_dict:
                    alias = alias_dict[national_stripped]
                    target_canonical_id = f"{sport}_team_{sanitize_canonical_slug(alias)}"

    # Step 5: Safe stripped name match within same league_id
    if not target_canonical_id and league_id:
        stripped_name = safe_stripped_team_name(raw_name)
        if stripped_name and stripped_name != norm_name:
            stripped_matches = _stored_name_rows(sport, stripped_name, league_id)
            if stripped_matches:
                candidate_ids = {m["canonical_id"] for m in stripped_matches}
                if len(candidate_ids) == 1:
                    target_canonical_id = list(candidate_ids)[0]

    # FAIL CLOSED: If no trusted canonical identity is resolved via steps 1-5, return None.
    # Unknown or ambiguous team names MUST NOT automatically generate synthetic canonical IDs.
    if not target_canonical_id:
        import logging
        logging.getLogger(__name__).warning(
            "Unresolved canonical team identity for raw_name=%r, provider=%r, provider_team_id=%r, league_id=%r",
            raw_name, provider, provider_team_id, league_id
        )
        return None

    # Save provider mapping into DB ONLY if auto_register is True, target_canonical_id was resolved, and provider ID exists
    if p_team_id_str and target_canonical_id and auto_register:
        storage.save_team_identity(
            sport=sport,
            canonical_id=target_canonical_id,
            provider=provider,
            provider_team_id=p_team_id_str,
            normalized_name=norm_name,
            display_name=raw_str or f"Team {p_team_id_str}",
            league_id=league_id,
        )

    return target_canonical_id


def register_canonical_team_identity(
    canonical_id: str,
    display_name: str,
    provider: str,
    provider_team_id: str | int,
    league_id: int = None,
    sport: str = "football",
) -> str:
    """
    Explicitly register a new canonical team identity with verified provider mapping.
    Used for controlled competition initialization and explicit seeding.
    """
    provider = str(provider).strip().lower()
    p_team_id_str = str(provider_team_id).strip()
    norm_name = normalize_team_name(display_name)

    storage.save_team_identity(
        sport=sport,
        canonical_id=canonical_id,
        provider=provider,
        provider_team_id=p_team_id_str,
        normalized_name=norm_name,
        display_name=display_name,
        league_id=league_id,
    )
    # A new mapping must be visible to the rest of the current scope.
    _IDENTITY_INDEX.pop(sport, None)
    _RESOLUTION_CACHE.clear()
    return canonical_id


def _bootstrap_provider_team_id(provider_team_id, league_id, norm_name):
    """
    Return ``(provider_team_id, synthetic)`` for one bootstrapped mapping.

    A source that supplies no team id still needs a stable, competition-scoped key
    so its resolved identity leaves database evidence. The historical
    ``<league_id>_<normalized_name>`` convention is preserved so mappings written
    by earlier runs keep resolving; the generated value is only ever used inside
    that source's own provider namespace and is never treated as a real provider
    team id.
    """
    if provider_team_id:
        return provider_team_id, False
    if league_id:
        return f"{league_id}_{norm_name}", True
    return norm_name, True


def _persist_bootstrapped_identity(
    sport,
    canonical_id,
    provider,
    provider_team_id,
    normalized_name,
    display_name,
    league_id,
    synthetic,
):
    """
    Record one bootstrap mapping without ever reassigning an existing identity.

    Returns the canonical id when the mapping is written, or when it already holds
    exactly this identity (which makes a repeated bootstrap idempotent). Returns
    None when the provider namespace already binds that provider team id to a
    different canonical team, or a generated id is bound to a different normalized
    name: the caller then fails closed instead of overwriting a mapping or raising
    mid-ingestion.
    """
    existing = storage.get_team_identity_by_provider(sport, provider, provider_team_id)
    if existing:
        if existing.get("canonical_id") != canonical_id:
            logger.warning(
                "Bootstrap identity conflict for %s/%s id %s: already mapped to %s, refusing %s",
                sport,
                provider,
                provider_team_id,
                existing.get("canonical_id"),
                canonical_id,
            )
            return None
        if synthetic:
            existing_norm = existing.get("normalized_name") or ""
            if existing_norm and existing_norm != normalized_name:
                logger.warning(
                    "Bootstrap generated id collision for %s/%s id %s: bound to %s, refusing %s",
                    sport,
                    provider,
                    provider_team_id,
                    existing_norm,
                    normalized_name,
                )
                return None
            return canonical_id

    try:
        storage.save_team_identity(
            sport=sport,
            canonical_id=canonical_id,
            provider=provider,
            provider_team_id=provider_team_id,
            normalized_name=normalized_name,
            display_name=display_name,
            league_id=league_id,
        )
        _IDENTITY_INDEX.pop(sport, None)
        _RESOLUTION_CACHE.clear()
    except ValueError as exc:
        logger.warning(
            "Bootstrap identity write rejected for %s/%s id %s: %s",
            sport,
            provider,
            provider_team_id,
            exc,
        )
        return None
    return canonical_id


def bootstrap_historical_team_identity(
    raw_name: str,
    provider: str,
    provider_team_id: str | int,
    league_id: int = None,
    sport: str = "football",
) -> str | None:
    """
    Controlled historical canonical team identity bootstrap mechanism.

    Used ONLY during trusted historical ingestion.
    First resolves against existing DB mappings, exact DB normalized names, and CANONICAL_TEAM_ALIASES.
    If an existing canonical ID matches, reuses that canonical ID across providers without creating duplicate IDs.
    Otherwise, generates a controlled canonical ID and saves the provider mapping to DB.
    """
    if not raw_name or not isinstance(raw_name, str) or not raw_name.strip():
        return None

    sport = str(sport).strip().lower() if sport else "football"
    provider = str(provider).strip().lower() if provider else ""
    if provider in INVALID_IDENTITY_PROVIDERS or not provider:
        return None

    p_team_id_str = None
    if provider_team_id is not None and str(provider_team_id).strip().lower() not in ("", "none", "nan"):
        p_team_id_str = str(provider_team_id).strip()

    raw_str = str(raw_name).strip() if (raw_name is not None and not isinstance(raw_name, bool)) else ""
    norm_name = normalize_team_name(raw_str) if raw_str else ""
    if not norm_name and not p_team_id_str:
        return None

    # Step 1: Preserve existing identity resolution first
    resolved = resolve_canonical_team_id(
        raw_name=raw_name,
        provider=provider,
        provider_team_id=p_team_id_str,
        league_id=league_id,
        sport=sport,
        auto_register=False,
    )

    if resolved:
        # Persist the resolution even when the provider supplied no team id.
        # The stored row carries the competition context that later
        # disambiguates the same club name in another league; without it an
        # alias-resolved bootstrap leaves no database evidence and the next
        # league's bootstrap silently reuses the canonical id instead of
        # minting a league-qualified one. The generated provider id keeps the
        # existing <league_id>_<name> convention used below.
        effective_p_id, synthetic = _bootstrap_provider_team_id(p_team_id_str, league_id, norm_name)
        return _persist_bootstrapped_identity(
            sport=sport,
            canonical_id=resolved,
            provider=provider,
            provider_team_id=effective_p_id,
            normalized_name=norm_name,
            display_name=raw_str or f"Team {effective_p_id}",
            league_id=league_id,
            synthetic=synthetic,
        )

    # Step 2: When existing resolution fails (unknown team), create and persist a deterministic canonical identity
    if not norm_name:
        return None

    # Check for name matches strictly within target league context
    matches = storage.get_team_identities_by_normalized_name(sport, norm_name, league_id)

    if matches:
        candidate_ids = {m["canonical_id"] for m in matches if isinstance(m, dict) and m.get("canonical_id")}
        if len(candidate_ids) > 1:
            # Ambiguous team name mapping to multiple existing canonical team IDs -> FAIL CLOSED
            return None
        elif len(candidate_ids) == 1:
            target_canonical = list(candidate_ids)[0]
            effective_p_id, synthetic = _bootstrap_provider_team_id(p_team_id_str, league_id, norm_name)
            return _persist_bootstrapped_identity(
                sport=sport,
                canonical_id=target_canonical,
                provider=provider,
                provider_team_id=effective_p_id,
                normalized_name=norm_name,
                display_name=raw_str,
                league_id=league_id,
                synthetic=synthetic,
            )

    # ESPN must never mint a new canonical team identity. If no existing
    # identity, alias or same-league mapping resolved above, fail closed.
    if _is_espn_provider(provider):
        return None

    slug = sanitize_canonical_slug(raw_str)
    if not slug or slug == "unknown":
        return None

    target_canonical = f"{sport}_team_{slug}"

    # Check if target_canonical collides with a team in another league or with a different name in storage
    existing_by_cid = storage.get_team_identities_by_canonical_id(sport, target_canonical)
    if existing_by_cid:
        for ex in existing_by_cid:
            ex_league = ex.get("league_id")
            ex_norm = ex.get("normalized_name", "")
            # Disambiguate if target_canonical is already registered for another league or different team name
            if (league_id is not None and ex_league != league_id) or (
                ex_norm and ex_norm != norm_name and safe_stripped_team_name(ex_norm) != safe_stripped_team_name(norm_name)
            ):
                if league_id:
                    target_canonical = f"{sport}_team_{league_id}_{slug}"
                    existing_by_cid_2 = storage.get_team_identities_by_canonical_id(sport, target_canonical)
                    if existing_by_cid_2:
                        for ex2 in existing_by_cid_2:
                            ex2_norm = ex2.get("normalized_name", "")
                            if ex2_norm and ex2_norm != norm_name and safe_stripped_team_name(ex2_norm) != safe_stripped_team_name(norm_name):
                                return None
                else:
                    return None
                break

    effective_p_id, synthetic = _bootstrap_provider_team_id(p_team_id_str, league_id, norm_name)
    return _persist_bootstrapped_identity(
        sport=sport,
        canonical_id=target_canonical,
        provider=provider,
        provider_team_id=effective_p_id,
        normalized_name=norm_name,
        display_name=raw_str or f"Team {effective_p_id}",
        league_id=league_id,
        synthetic=synthetic,
    )


def build_identity_conflict_report(sport="football"):
    """
    Report conflicting persisted identity mappings and a proposed reconciliation.

    Read-only. It never reassigns a provider mapping or edits a canonical id. A
    proposal is only offered when the configured alias map names a canonical
    target; otherwise the conflict is reported without a guessed resolution.
    """
    import json
    import os
    from collections import Counter
    from datetime import datetime, timezone

    sport = str(sport or "football").strip().lower()
    rows = storage.list_team_identities(sport)
    by_name = {}
    by_canonical = {}
    provider_counts = Counter()
    for row in rows:
        provider_counts[row.get("provider") or "unknown"] += 1
        name_key = (row.get("normalized_name") or "", row.get("league_id"))
        by_name.setdefault(name_key, set()).add(row.get("canonical_id"))
        by_canonical.setdefault(row.get("canonical_id"), set()).add(row.get("normalized_name") or "")

    alias_map = _get_sport_alias_map(sport)
    conflicts = []
    for (normalized_name, league_id), canonical_ids in sorted(
        by_name.items(), key=lambda item: (str(item[0][0]), str(item[0][1]))
    ):
        if len(canonical_ids) <= 1:
            continue
        proposal = None
        if league_id is not None:
            alias_target = alias_map.get((normalized_name, league_id))
            if alias_target:
                proposal = f"{sport}_team_{sanitize_canonical_slug(alias_target)}"
        conflicts.append({
            "normalized_name": normalized_name,
            "league_id": league_id,
            "canonical_ids": sorted(cid for cid in canonical_ids if cid),
            "proposed_canonical_id": proposal,
            "proposed_action": (
                "review_and_consolidate_to_proposed_id" if proposal
                else "manual_review_no_configured_alias"
            ),
        })

    variants = [
        {
            "canonical_id": canonical_id,
            "normalized_names": sorted(name for name in names if name),
        }
        for canonical_id, names in by_canonical.items()
        if canonical_id and len({name for name in names if name}) > 1
    ]

    report = {
        "report_type": "team_identity_conflicts",
        "sport": sport,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mutated": False,
        "mapping_count": len(rows),
        "provider_counts": dict(provider_counts),
        "conflicting_name_groups": conflicts,
        "conflicting_name_group_count": len(conflicts),
        "canonical_id_name_variants": sorted(variants, key=lambda item: item["canonical_id"]),
        "limitations": (
            "Read-only. Production mapping consolidation is a separate review and "
            "is not performed by this repository."
        ),
    }
    try:
        report_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "data", "historical_runs"
        )
        os.makedirs(report_dir, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = os.path.join(report_dir, f"team_identity_conflicts_{timestamp}.json")
        with open(path, "w", encoding="utf-8") as report_file:
            json.dump(report, report_file, indent=2, sort_keys=True, default=str)
        report["report_path"] = path
    except OSError as exc:
        report["report_path"] = None
        report["report_error"] = str(exc)

    print("\n=== TEAM IDENTITY CONFLICT REPORT ===", flush=True)
    print(
        f"  mappings={len(rows)} conflicting_name_groups={len(conflicts)} "
        f"canonical_variants={len(variants)}",
        flush=True,
    )
    for conflict in conflicts[:50]:
        print(
            f"  {conflict['normalized_name']!r} league={conflict['league_id']} -> "
            f"{conflict['canonical_ids']} proposed={conflict['proposed_canonical_id']}",
            flush=True,
        )
    if report.get("report_path"):
        print(f"  report: {report['report_path']}", flush=True)
    return report


def verify_basketball_aliases(configured_aliases, verified_aliases):
    """Read-only verification of basketball alias mappings.

    Returns a list of issue dictionaries. Never mutates input and never writes
    to storage. Invariants checked:

    - every configured alias has a non-empty target
    - no two configured aliases collapse to the same canonical id
    - verified aliases must be configured
    - configured-but-unverified aliases are reported (not usable by historical
      reconstruction until verified)
    """
    issues = []
    configured = configured_aliases or {}
    verified = set(verified_aliases or [])

    canonical_to_aliases = {}
    for alias_key, target in configured.items():
        if not target or (isinstance(target, str) and not target.strip()):
            issues.append({"alias": alias_key, "issue": "empty_target"})
            continue
        canonical_id = "basketball_team_{}".format(sanitize_canonical_slug(str(target)))
        canonical_to_aliases.setdefault(canonical_id, []).append(alias_key)

    for canonical_id, alias_keys in canonical_to_aliases.items():
        if len(alias_keys) > 1:
            issues.append(
                {
                    "canonical_id": canonical_id,
                    "issue": "multiple_aliases_same_canonical",
                    "aliases": sorted(str(k) for k in alias_keys),
                }
            )

    for verified_key in verified:
        if verified_key not in configured:
            issues.append({"alias": verified_key, "issue": "verified_alias_not_configured"})

    for configured_key in configured:
        if configured_key not in verified:
            issues.append({"alias": configured_key, "issue": "configured_but_unverified"})

    return issues
