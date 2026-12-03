import os
import socket
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import config
import storage


# Legacy acquisition suites were written against the retired CSV -> SoccerData
# chain. They exercise resolver integration, not the new OpenFootball/OpenLigaDB
# stages, so those stages are stubbed for those modules only. Tests that patch a
# provider explicitly override these defaults. This keeps the suites offline and
# prevents a provider timeout from being mistaken for an assertion failure.
_LEGACY_RESOLVER_MODULES = {
    "test_historical_sync",
    "test_historical_completion_integrity",
    "test_historical_hardening",
    "test_historical_ingestion_integrity",
    "test_p0_p1_integrity_repair",
    "test_phase3_production_integration",
    "test_direct_csv_and_resiliency",
    "test_provider_neutral_identity",
    "test_resume_queue_and_cli",
    "test_rolling_backtest_window",
    "test_database_first_production",
    "test_efficiency_and_telegram",
    "test_data_resolver",
    "test_soccerdata_provider",
}

# These modules do not test the SoccerData adapters directly, so their fallback
# legs can be stubbed too. test_soccerdata_provider drives the real adapter, and
# test_direct_csv_and_resiliency asserts on its own patches, so both are left
# out. Every test that asserts on a SoccerData or CSV leg patches it explicitly,
# which takes precedence over the stub below.
_SOCCERDATA_STUB_MODULES = _LEGACY_RESOLVER_MODULES - {
    "test_direct_csv_and_resiliency",
    "test_soccerdata_provider",
}

# Modules whose sync calls do not always patch the CSV provider. An empty CSV
# response is the honest offline default; explicit test patches still win.
_CSV_STUB_MODULES = {
    "test_historical_hardening",
    "test_efficiency_and_telegram",
    "test_database_first_production",
    "test_provider_neutral_identity",
    "test_resume_queue_and_cli",
    "test_rolling_backtest_window",
}

# The SoccerData adapters run their scrape in a fresh subprocess, which the
# in-process socket guard cannot reach. Stubbing the adapter entry points is what
# keeps a deterministic test deterministic; before this, a sync test that only
# patched API-Football and Football-Data fell through to a live MatchHistory
# scrape and held a CI worker until the job timed out.


# Modules that exercise the legacy two-route resolver directly. The resolver now
# refuses to run unless a caller opts in explicitly, because API-Football and
# football-data.org are retired from the active bot; these suites are the
# authorized legacy callers.
_LEGACY_RESOLVER_OPT_IN_MODULES = _LEGACY_RESOLVER_MODULES | {
    "test_architecture_boundary",
    "test_multi_source_football",
    "test_coverage_fallback_scenarios",
    "test_zero_network_and_provider_order",
    "test_provider_identity_regression",
    "test_main",
    "test_phase3_production_integration",
    "test_historical_workflow_verification",
    "test_neon_persistence_b2",
    "test_predictions",
}


@pytest.fixture(autouse=True)
def allow_legacy_provider_resolver(monkeypatch, request):
    module = request.module.__name__.rsplit(".", 1)[-1]
    if module in _LEGACY_RESOLVER_OPT_IN_MODULES:
        monkeypatch.setenv("ENABLE_RETIRED_PROVIDER_RESOLVER", "1")


@pytest.fixture(autouse=True)
def stub_unmocked_historical_stages(monkeypatch, request):
    module = request.module.__name__.rsplit(".", 1)[-1]
    if module not in _LEGACY_RESOLVER_MODULES:
        return

    def unavailable(*args, **kwargs):
        return "SOURCE_NOT_AVAILABLE", [], {"status": "SOURCE_NOT_AVAILABLE"}

    for name in ("get_json_games", "get_txt_games", "get_international_games"):
        monkeypatch.setattr(f"openfootball_provider.{name}", unavailable)
    monkeypatch.setattr("openligadb_provider.get_games", unavailable)

    if module in _SOCCERDATA_STUB_MODULES:
        for name in ("get_fbref_games", "get_match_history_games", "get_sofascore_historical_games"):
            monkeypatch.setattr(f"soccerdata_provider.{name}", unavailable)

    if module in _CSV_STUB_MODULES:
        monkeypatch.setattr("data_resolver._fetch_direct_csv_league_fixtures", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def block_unmocked_external_network(monkeypatch):
    """Make a real outbound connection fail fast instead of hanging the suite.

    The pull-request suite is deterministic: every provider boundary is mocked or
    stubbed. Before this guard, one test that reached a live SoccerData scrape
    blocked a worker until the CI job hit its 30-minute limit. Loopback and unix
    sockets stay usable for the disposable PostgreSQL server; a test that truly
    needs a live provider must opt out explicitly with
    ``@pytest.mark.live_provider`` and run in the separate integration workflow.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _is_local(address):
        # AF_UNIX addresses are paths, not routable endpoints.
        if isinstance(address, (str, bytes)):
            return True
        try:
            host = str(address[0])
        except (IndexError, TypeError):
            return True
        return (
            host in {"", "localhost", "::1", "0.0.0.0"}
            or host.startswith("127.")
            or host.startswith("::ffff:127.")
        )

    def guarded_connect(self, address):
        if not _is_local(address):
            raise OSError(
                f"external network access is blocked in the deterministic test suite: {address!r}"
            )
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        if not _is_local(address):
            raise OSError(
                f"external network access is blocked in the deterministic test suite: {address!r}"
            )
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


@pytest.fixture(autouse=True)
def reset_market_evidence_cache():
    """The selector caches settled evidence once per process; each test has its
    own database, so the cache must not leak between tests."""
    import market_intelligence

    market_intelligence.reset_evidence_cache()
    yield
    market_intelligence.reset_evidence_cache()


@pytest.fixture(autouse=True)
def isolate_test_db(tmp_path, monkeypatch):
    """
    Ensure every test runs against a clean, isolated temporary database and cache directory.
    This prevents cross-test contamination and ensures persistent DB cache hits/misses are deterministic.
    """
    db_file = tmp_path / "test_isolated.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(config, "NEON_DATABASE_URL", None)
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "ENVIRONMENT", "development")
    storage.init_db()
