"""Root test-suite fixtures.

Environment hygiene for orchestrator-level tests: `run_build` /
`run_patch` with ``no_plugins=True`` set ``BATHO_RULES_ENABLED=false``
process-wide (spawned extraction workers must inherit it through the
environment), which would otherwise leak into later in-process tests and
silently disable rule loading for them.
"""

from __future__ import annotations

import os

import pytest



@pytest.fixture(autouse=True)
def _restore_batho_rules_enabled_env():
    """Snapshot and restore ``BATHO_RULES_ENABLED`` around every test."""
    saved = os.environ.get("BATHO_RULES_ENABLED")
    yield
    if saved is None:
        os.environ.pop("BATHO_RULES_ENABLED", None)
    else:
        os.environ["BATHO_RULES_ENABLED"] = saved
