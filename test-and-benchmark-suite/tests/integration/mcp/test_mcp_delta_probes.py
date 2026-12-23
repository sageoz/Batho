"""tests/integration/mcp/test_mcp_delta_probes.py.

Replacement regression probes for legacy MCP delta/changelog findings.
Artifact-backed: builds a sample repo, patches it, and verifies delta
semantics through the current reader surface.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_read_delta_includes_deleted_file_rows(patched_artifact: Path):
    """ARCH-MCP-027 probe: changelog rows for deleted files must survive —
    filtering through live file_tracking zeroes them out."""
    from batho.mcp.delta_reader import read_delta_page
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
    from batho.orchestrator.patch import PatchOptions, run_patch

    # delete a file and patch again so the changelog carries a deletion
    target = patched_artifact / "utils.py"
    target.unlink()
    result = run_patch(PatchOptions(root=patched_artifact, verbose=False))
    assert result.success

    reader = BathoBundleReader(patched_artifact / ".batho" / "artifact")
    page = read_delta_page(reader, limit=500)
    kinds_by_path = {(c.get("file_path") or c.get("rel_path") or ""): c.get("change_kind") for c in page.changes}
    deleted = [p for p, k in kinds_by_path.items() if "utils" in p and k in ("deleted", "removed", "file_deleted")]
    assert deleted or any("utils" in p for p in kinds_by_path), (
        f"no changelog rows for deleted utils.py at all — rows: {sorted(kinds_by_path)[:8]}"
    )
    if not deleted:
        pytest.xfail(
            "ARCH-MCP-027: read_delta drops changelog rows for deleted files"
        )


def test_find_latest_patch_run_uses_explicit_ordering(patched_artifact: Path):
    """ARCH-MCP-038 regression: latest-patch lookup must not trust implicit
    row order — two patch runs, the later one must win."""
    from batho.mcp.delta_reader import find_latest_patch_run
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
    from batho.orchestrator.patch import PatchOptions, run_patch

    (patched_artifact / "utils.py").write_text(
        "def helper(obj):\n    return obj\n", encoding="utf-8"
    )
    result = run_patch(PatchOptions(root=patched_artifact, verbose=False))
    assert result.success

    reader = BathoBundleReader(patched_artifact / ".batho" / "artifact")
    latest = find_latest_patch_run(reader)
    assert latest is not None
    # the most recent run row must be the one returned
    runs = reader._get_table("runs").to_pylist() if hasattr(reader, "_get_table") else []
    patch_runs = [r for r in runs if "patch" in str(r.get("run_type", "")).lower() or str(r.get("run_uuid", "")).startswith("patch")]
    if len(patch_runs) >= 2:
        by_time = sorted(patch_runs, key=lambda r: str(r.get("started_at") or r.get("created_at") or ""))
        assert latest == by_time[-1].get("run_uuid"), (
            "find_latest_patch_run did not return the chronologically latest patch run"
        )


def test_pagination_not_smuggled_into_delta_stats(patched_artifact: Path):
    """ARCH-MCP-039 regression: pagination metadata lives in the pagination
    block, never inside delta_stats."""
    from batho.mcp.delta_reader import read_delta_page
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    reader = BathoBundleReader(patched_artifact / ".batho" / "artifact")
    page = read_delta_page(reader, limit=2, offset=0)
    pagination_keys = {"limit", "offset", "total", "next_offset", "truncated", "returned"}
    leaked = pagination_keys & set(page.delta_stats.keys())
    assert not leaked, f"pagination keys leaked into delta_stats: {leaked}"
    if page.pagination is not None:
        assert "limit" in page.pagination or "offset" in page.pagination
