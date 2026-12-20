"""ARCH-MCP-013: actionable, truthful, validated list pagination."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path):
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


@pytest.mark.asyncio
async def test_arch_mcp_013_search_entities_offset_and_validation(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    first = await app.call_tool(
        "search_entities", {"repo": "sample", "query": "main", "limit": 1, "offset": 0}
    )
    second = await app.call_tool(
        "search_entities", {"repo": "sample", "query": "main", "limit": 1, "offset": 1}
    )
    assert not first.is_error and not second.is_error
    ids1 = [r["id"] for r in first.structured_content["results"]]
    ids2 = [r["id"] for r in second.structured_content["results"]]
    assert ids1 and ids2 and ids1 != ids2
    pg = second.structured_content["meta"]["pagination"]
    assert pg["offset"] == 1 and pg["limit"] == 1
    assert pg["total"] >= 2
    for bad in ({"limit": 0}, {"limit": -1}, {"limit": 501}, {"offset": -1}):
        res = await app.call_tool(
            "search_entities", {"repo": "sample", "query": "main", **bad}
        )
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_arch_mcp_013_list_runs_offset_and_validation(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    all_res = await app.call_tool("batho_list_runs", {"repo": "sample", "limit": 50})
    assert not all_res.is_error
    total = all_res.structured_content["total_runs"]
    assert total >= 2
    page0 = await app.call_tool(
        "batho_list_runs", {"repo": "sample", "limit": 1, "offset": 0}
    )
    page1 = await app.call_tool(
        "batho_list_runs", {"repo": "sample", "limit": 1, "offset": 1}
    )
    assert not page0.is_error and not page1.is_error
    assert len(page0.structured_content["runs"]) == 1
    assert len(page1.structured_content["runs"]) == 1
    pg1 = page1.structured_content["meta"]["pagination"]
    assert pg1["offset"] == 1 and pg1["total"] == total and pg1["limit"] == 1
    for bad in ({"limit": 0}, {"limit": -1}, {"offset": -1}):
        res = await app.call_tool("batho_list_runs", {"repo": "sample", **bad})
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_arch_mcp_013_history_truthful_pagination_over_50(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    rows = [
        {
            "entity_id": "ent|main.py::main",
            "run_uuid": f"r{i}",
            "base_run_uuid": f"r{i - 1}",
            "file_id": 1,
            "file_path": "main.py",
            "entity_name": "main",
            "entity_type": "FUNCTION",
            "change_kind": "modified",
            "changed_fields": ["body"],
        }
        for i in range(60)
    ]
    monkeypatch.setattr(
        BathoBundleReader,
        "get_file_node_history",
        lambda self, entity_id, **kwargs: list(rows),
    )
    app = _app(tmp_path, built_artifact)

    default_res = await app.call_tool(
        "batho_history", {"repo": "sample", "entity_id": "ent|main.py::main"}
    )
    assert not default_res.is_error, default_res.structured_content
    sc = default_res.structured_content
    pg = sc["meta"]["pagination"]
    assert len(sc["history"]) == 50
    assert pg["total"] == 60 and pg["limit"] == 50 and pg["truncated"] is True
    assert pg["next_offset"] == 50

    page2 = await app.call_tool(
        "batho_history",
        {"repo": "sample", "entity_id": "ent|main.py::main", "limit": 10, "offset": 50},
    )
    assert not page2.is_error
    pg2 = page2.structured_content["meta"]["pagination"]
    assert len(page2.structured_content["history"]) == 10
    assert pg2["total"] == 60 and pg2["offset"] == 50
    assert pg2["truncated"] is False and pg2["next_offset"] is None

    for bad in ({"limit": 0}, {"limit": -1}, {"offset": -1}):
        res = await app.call_tool(
            "batho_history",
            {"repo": "sample", "entity_id": "ent|main.py::main", **bad},
        )
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_arch_mcp_013_history_does_not_invalidate_pool(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.mcp._support.context import ReaderPool

    app = _app(tmp_path, built_artifact)
    warm = await app.call_tool(
        "batho_history", {"repo": "sample", "file_path": "main.py"}
    )
    assert not warm.is_error

    def _boom(*_args, **_kwargs):
        raise AssertionError("read-only history invalidated the reader pool")

    monkeypatch.setattr(ReaderPool, "invalidate", _boom)
    second = await app.call_tool(
        "batho_history", {"repo": "sample", "file_path": "main.py"}
    )
    assert not second.is_error


@pytest.mark.asyncio
async def test_arch_mcp_013_history_run_and_file_pagination(
    patched_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, patched_artifact)
    res = await app.call_tool(
        "batho_history", {"repo": "sample", "file_path": "utils.py", "limit": 1, "offset": 0}
    )
    assert not res.is_error
    pg = res.structured_content["meta"]["pagination"]
    changes = res.structured_content["changes"]
    assert pg["limit"] == 1 and pg["offset"] == 0
    assert pg["total"] >= len(changes)
    if pg["total"] > 1:
        assert len(changes) == 1 and pg["truncated"] is True and pg["next_offset"] == 1


@pytest.mark.asyncio
async def test_arch_mcp_013_get_delta_validates_bounds(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    for bad in ({"limit": 0}, {"limit": -1}, {"offset": -1}, {"limit": 501}):
        res = await app.call_tool("get_delta", {"repo": "sample", **bad})
        assert res.is_error, bad
        assert res.structured_content["error_type"] == "client_error"
