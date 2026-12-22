"""Wave 3B: renderer hint generation + standardized ToolResult.meta (ARCH-MCP-MERGED-008)."""

from __future__ import annotations

import shutil
from pathlib import Path

from tests.support.paths import REPO_ROOT
from typing import Any

import pytest

from batho.mcp.graph_builder import build_dual_output
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build

_FIXTURE_REPO = REPO_ROOT / "test-and-benchmark-suite" / "tests" / "fixtures" / "enrich_repo"


def test_render_hint_uses_tool_name() -> None:
    rows = [
        {
            "file_id": 1,
            "entity_id": "ent|a.py::alpha",
            "name": "alpha",
            "entity_type": "FUNCTION",
            "start_line": 1,
            "end_line": 3,
            "signature": "def alpha():",
            "is_exported": True,
            "fqn": "a.alpha",
        }
    ]
    markdown, _structured = build_dual_output(
        rows,
        [],
        {1: "a.py"},
        max_tokens=1,
        limit=5,
        offset=10,
        tool_name="batho_query",
    )
    assert "More: batho_query(offset=15, limit=5)" in markdown
    assert "More: graph_query(" not in markdown
    query_src = (REPO_ROOT / "batho" / "mcp" / "merged" / "query.py").read_text(
        encoding="utf-8"
    )
    assert 'markdown.replace("More: graph_query("' not in query_src


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("meta_channel") / "repo"
    shutil.copytree(
        _FIXTURE_REPO, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    result = run_build(BuildOptions(root=root))
    assert result.success, result.warnings
    return root


def _entity_and_file(repo: Path) -> tuple[str, str]:
    from batho.modules.storage.arrow_bundle.reader import (  # noqa: PLC0415
        BathoBundleReader,
    )

    reader = BathoBundleReader(repo / ".batho" / "artifact")
    rows = reader.read_table("agent_views").to_pylist()
    row = next(r for r in rows if str(r.get("entity_id", "")).startswith("ent|"))
    tracking = reader.get_all_file_tracking()
    file_path = next(iter(tracking))
    return str(row["entity_id"]), file_path


@pytest.mark.asyncio
async def test_meta_channel_standardized(
    tmp_path: Path, built_repo: Path
) -> None:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(built_repo))
    app = create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )
    entity_id, file_path = _entity_and_file(built_repo)
    calls: dict[str, dict[str, Any]] = {
        "batho_overview": {},
        "batho_changes": {},
        "batho_communities": {},
        "batho_context": {"scope": {"kind": "entity", "value": entity_id}},
        "batho_entity": {"entity_id": entity_id},
        "batho_file": {"file_path": file_path},
        "batho_impact": {"scope": {"kind": "entity", "value": entity_id}},
        "batho_metadata": {},
        "batho_query": {},
        "batho_refine_plan": {},
        "batho_refine_validate": {
            "files": [
                {
                    "path": "decisions.json",
                    "kind": "community_decisions",
                    "content": (
                        '{"schema_version": "batho.community_decisions.v2", '
                        '"entries": []}'
                    ),
                }
            ]
        },
        "batho_verify": {"entities": [{"id": entity_id}]},
        "batho_capabilities": {},
    }
    for tool_name, args in calls.items():
        res = await app.call_tool(tool_name, {"repo": "sample", **args})
        assert not res.is_error, f"{tool_name}: {res.content}"
        sc_meta = res.structured_content["meta"]
        assert isinstance(res.meta, dict), f"{tool_name} missing ToolResult.meta"
        assert res.meta == {
            "repo": sc_meta["repo"],
            "resolved_via": sc_meta["resolved_via"],
            "artifact_generation": sc_meta["artifact_generation"],
        }, f"{tool_name}: {res.meta}"
