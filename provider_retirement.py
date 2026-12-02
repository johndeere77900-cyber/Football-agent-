"""Single production gate for the retired-provider reproduction switch.

API-Football, football-data.org API and API-Basketball are retired from active
acquisition. Their adapters and historical records are preserved, and the
legacy routes remain reproducible through exactly one switch:
``ENABLE_RETIRED_PROVIDER_RESOLVER``.

That switch is a **local reproduction control only**. It is refused whenever the
process is a production run — ``ENVIRONMENT=production`` or ``REQUIRE_NEON`` set
to a truthy value, including when only one of those indicators is present. The
gate lives here, in one place, so ``main.py``, ``data_resolver.py`` and
``historical_sync.py`` cannot drift apart: a caller-level check must never be
weaker than the resolver-level guard behind it.
"""

from __future__ import annotations

import os
import sys

OPT_IN_ENV = "ENABLE_RETIRED_PROVIDER_RESOLVER"

_TRUTHY = frozenset({"1", "true", "yes"})
_warned = False


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def opt_in_requested() -> bool:
    """True when the legacy reproduction switch is present in the environment."""
    return _truthy(os.environ.get(OPT_IN_ENV, ""))


def production_environment() -> bool:
    """True for a production run, including a process that only requires Neon.

    Both ``config`` and the live environment are consulted, so a value set after
    import (a subprocess, a test, a wrapper) is still honoured.
    """
    import config

    environments = {
        str(getattr(config, "ENVIRONMENT", "") or "").strip().lower(),
        str(os.environ.get("ENVIRONMENT", "") or "").strip().lower(),
    }
    require_neon = bool(getattr(config, "REQUIRE_NEON", False)) or _truthy(
        os.environ.get("REQUIRE_NEON", "")
    )
    return "production" in environments or require_neon


def retired_provider_opt_in() -> bool:
    """True only for an explicitly authorized, non-production legacy run.

    A production process never gets a retired-provider execution path, even when
    the environment variable is set by mistake, by a stale workflow or by an
    indirect caller.
    """
    global _warned
    if not opt_in_requested():
        return False
    if production_environment():
        if not _warned:
            _warned = True
            print(
                f"WARNING: {OPT_IN_ENV} is ignored in a production environment; "
                "retired provider routes stay closed.",
                file=sys.stderr,
                flush=True,
            )
        return False
    return True


def reset_warning_state() -> None:
    """Test helper: forget that the production refusal was already announced."""
    global _warned
    _warned = False


__all__ = [
    "OPT_IN_ENV",
    "opt_in_requested",
    "production_environment",
    "retired_provider_opt_in",
    "reset_warning_state",
]
