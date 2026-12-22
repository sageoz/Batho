"""Harness-only MCP golden descriptor coverage."""

from __future__ import annotations

import json
from pathlib import Path

from tests.support.paths import GOLDEN_ROOT

from batho.mcp.profiles import PROFILE_TOOLS

GOLDEN = GOLDEN_ROOT / "mcp" / "tool_definitions_harness_22.json"


def test_harness_golden_descriptor_catalog():
    descriptors = json.loads(GOLDEN.read_text(encoding="utf-8"))
    names = [item["name"] for item in descriptors]
    assert names == sorted(names)
    assert set(names) == set(PROFILE_TOOLS["harness"])
    assert len(names) == 22
    for item in descriptors:
        assert item["profiles"] == ["harness"]
        assert item["inputSchema"]
        assert item["outputSchema"]
