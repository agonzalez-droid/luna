import pytest
"""Point LUNA_HOME at a throwaway directory before any luna module is imported.

core.config computes PATHS once at import time and core.audit binds the audit
db path as a default argument, so monkeypatching PATHS later does not reach
everything. Setting the env var here, before collection imports luna, does.
"""
import os
import sys
import tempfile

# Always a throwaway, even when the shell already exports LUNA_HOME (the .cmd wrappers do):
# on 2026-10-29 a pytest run inside packs_eval.cmd wrote its 4-parcel fixture into the real
# data/health/property.json and the dashboard reported 4 parcels for a 651k-row database.
if not any(m.startswith("luna.") for m in sys.modules):
    os.environ["LUNA_HOME"] = tempfile.mkdtemp(prefix="luna-test-")
    os.environ.pop("PROPERTY_DB", None)


@pytest.fixture(autouse=True)
def _plenty_of_disk(monkeypatch):
    """The disk guard reads the real drive; on a full laptop every chat test would see "drive nearly full"
    instead of the path under test. Tests of the guard itself patch disk_free_gb explicitly."""
    from luna.core import llm
    monkeypatch.setattr(llm, "disk_free_gb", lambda path=None: 100.0)


@pytest.fixture(autouse=True)
def _no_live_ollama(monkeypatch):
    """A laptop with Ollama running would answer the tests that expect the offline fallback. Point the
    client at a closed port; tests that model a reachable Ollama patch _ollama / httpx themselves."""
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
