"""Orchestrator test fixtures.

Temporary bridge: Wave 5B adds the public ``ManifestParser.find_manifests``
API; until that lane merges, the orchestrator calls the public name it will
expose. When the public method exists this fixture is a no-op.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _bridge_manifest_parser_public_api(monkeypatch):
    from batho.modules.dependency.manifest_parser import ManifestParser

    if not hasattr(ManifestParser, "find_manifests"):
        monkeypatch.setattr(
            ManifestParser,
            "find_manifests",
            ManifestParser._find_manifests,
            raising=False,
        )
    yield
