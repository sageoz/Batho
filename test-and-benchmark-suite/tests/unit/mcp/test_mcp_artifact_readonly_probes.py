"""tests/unit/mcp/test_mcp_artifact_readonly_probes.py.

Replacement regression probes for legacy MCP findings whose original tests
were deleted in the harness migration. Each probe pins the correct behavior
through the current surface; where the defect is still present the test is
an xfail probe citing its finding ID — it flips green automatically when
the underlying bug is fixed.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_readonly_reader_construction_creates_no_artifact_dir(tmp_path: Path):
    """ARCH-MCP-009 probe: read-only artifact access must not create
    ``.batho/artifact`` — missing-artifact semantics stay honest."""
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    repo = tmp_path / "repo"
    repo.mkdir()
    created_marker = repo / ".batho" / "artifact"
    try:
        BathoBundleReader(repo / ".batho")
    except Exception:
        pass  # construction may fail on missing data; the fs contract is what matters
    assert not created_marker.exists(), (
        "read-only reader construction created .batho/artifact — defeats "
        "missing-artifact detection (ARCH-MCP-009)"
    )

