"""Regression tests for open gaps closed after Spec 01/02:
G1 fields projection output schema, G2 batho_load directory support,
G5 structured node file population, G6 symbol_roles node filtering, G7 community label precedence.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader
from batho.orchestrator.load import LoadOptions, run_load


def _schema_errors(app, tool_name: str, payload: object) -> list[str]:
    tools = {t.name: t for t in asyncio.run(app.list_tools())}
    tool = tools[tool_name]
    schema = tool.output_schema
    assert schema is not None
    return [e.message for e in Draft202012Validator(schema).iter_errors(payload)]


def _call(app, name: str, args: dict):
    return asyncio.run(app.call_tool(name, args))


def test_g1_fields_projection_validates_against_legacy_output_schema(built_artifact: Path, tmp_path: Path):
    app = create_app(root=str(built_artifact), registry_path=tmp_path / "repos.json", disabled_tools=set())
    res = _call(app, "graph_query", {"fields": ["id", "name"], "limit": 2})
    assert not res.is_error
    assert res.structured_content["graph"]["nodes"]
    for node in res.structured_content["graph"]["nodes"]:
        assert set(node.keys()) == {"id", "name"}
    assert _schema_errors(app, "graph_query", res.structured_content) == []

    res_ent = _call(app, "get_entity", {
        "entity_id": res.structured_content["graph"]["nodes"][0]["id"],
        "fields": ["id", "name", "file"],
    })
    assert not res_ent.is_error
    assert _schema_errors(app, "get_entity", res_ent.structured_content) == []


def test_g5_structured_node_file_populated(built_artifact: Path, tmp_path: Path):
    app = create_app(root=str(built_artifact), registry_path=tmp_path / "repos.json", disabled_tools=set())
    reader = _get_reader(str(built_artifact))
    ft = {int(r["file_id"]): r["file_path"] for r in reader._get_table("file_tracking").to_pylist()}
    row = next(r for r in reader._get_table("agent_views").to_pylist() if r.get("file_id") in ft and not r["entity_id"].startswith("unresolved:"))

    res = _call(app, "graph_query", {"include_unresolved": True, "entity_types": [row["entity_type"]], "limit": 50})
    assert not res.is_error
    nodes_by_id = {n["id"]: n for n in res.structured_content["graph"]["nodes"]}
    assert nodes_by_id[row["entity_id"]]["file"] == ft[int(row["file_id"])]

    res_file = _call(app, "get_file_graph", {"file_path": ft[int(row["file_id"])]})
    assert not res_file.is_error
    file_nodes = res_file.structured_content["graph"]["nodes"]
    selected = next(n for n in file_nodes if n["id"] == row["entity_id"])
    assert selected["file"] == ft[int(row["file_id"])]
    known_paths = set(ft.values())
    for node in file_nodes:
        assert node["file"] in known_paths

    res_ent = _call(app, "get_entity", {"entity_id": row["entity_id"]})
    assert not res_ent.is_error
    assert res_ent.structured_content["graph"]["nodes"][0]["file"] == ft[int(row["file_id"])]


def test_g6_graph_query_symbol_roles_filters_nodes_to_participants(built_artifact: Path, tmp_path: Path):
    app = create_app(root=str(built_artifact), registry_path=tmp_path / "repos.json", disabled_tools=set())
    reader = _get_reader(str(built_artifact))
    from batho.core.schemas import SymbolRole
    mask = int(SymbolRole.Import)
    rels_rows = reader._get_table("rels_views").to_pylist()
    matching = [r for r in rels_rows if (r.get("roles") or 0) & mask]
    # Find a role that has at least one matching relationship, else use WriteAccess empty check.
    role_name = "Import" if matching else "WriteAccess"
    mask = int(SymbolRole.Import) if matching else int(SymbolRole.WriteAccess)
    expected_ids: set[str] = set()
    for r in rels_rows:
        if (r.get("roles") or 0) & mask:
            for k in ("source_id", "target_id"):
                if r.get(k):
                    expected_ids.add(r[k])

    res = _call(app, "graph_query", {"symbol_roles": [role_name], "limit": 200})
    assert not res.is_error
    node_ids = {n["id"] for n in res.structured_content["graph"]["nodes"]}
    assert node_ids <= expected_ids
    if expected_ids:
        assert res.structured_content["meta"]["total_nodes"] <= len(expected_ids)
    else:
        assert node_ids == set()
        assert res.structured_content["meta"]["total_nodes"] == 0


def test_g7_get_communities_prefers_llm_label(built_artifact: Path, tmp_path: Path):
    repo = tmp_path / "repo"
    shutil.copytree(built_artifact, repo)
    art = repo / ".batho" / "artifact"
    meta = json.loads((art / "meta.json").read_text(encoding="utf-8"))
    comm_name = meta["active_files"].get("communities")
    assert comm_name
    reader = _get_reader(str(repo))
    rows = reader._get_table("communities").to_pylist()
    assert rows
    rows[0]["heuristic_label"] = "Heuristic First"
    rows[0]["llm_label"] = "LLM Applied Label"
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
    tmp = art / "communities.fix.tmp.ipc"
    write_simple_ipc(rows, COMMUNITIES_SCHEMA, tmp)
    tmp.replace(art / comm_name)
    app = create_app(root=str(repo), registry_path=tmp_path / "repos.json", disabled_tools=set())
    res = _call(app, "get_communities", {"detail": "summary"})
    assert not res.is_error
    target_id = int(rows[0]["community_id"])
    row = next(r for r in res.structured_content["communities"] if r["community_id"] == target_id)
    assert row["label"] == "LLM Applied Label"


def test_g2_batho_load_accepts_unpacked_artifact_directory(built_artifact: Path, tmp_path: Path):
    src_artifact = tmp_path / "source_artifact"
    shutil.copytree(built_artifact / ".batho" / "artifact", src_artifact)
    target_root = tmp_path / "target_repo"
    target_root.mkdir()

    # Core run_load directory path.
    result = run_load(LoadOptions(root=target_root, artifact_path=src_artifact, force=True, rebuild_bsg=False))
    assert result.success, result.message
    assert (target_root / ".batho" / "artifact" / "meta.json").is_file()
    assert result.generation >= 1

    # MCP batho_load tool with an unpacked .batho dir inside the repo.
    mcp_root = tmp_path / "mcp_repo"
    (mcp_root / ".batho").mkdir(parents=True)
    shutil.copytree(built_artifact / ".batho" / "artifact", mcp_root / ".batho" / "artifact-source")
    app = create_app(root=str(mcp_root), registry_path=tmp_path / "repos.json", disabled_tools=set())
    res = _call(app, "batho_load", {"artifact_path": ".batho/artifact-source", "force": False})
    assert not res.is_error, res.content
    assert res.structured_content["success"] is True
    assert (mcp_root / ".batho" / "artifact" / "meta.json").is_file()

    # Already-active bundle directory is an idempotent no-op.
    same = run_load(LoadOptions(root=mcp_root, artifact_path=mcp_root / ".batho" / "artifact", force=False, rebuild_bsg=False))
    assert same.success and "already the active bundle" in same.message


def test_g8_graph_output_edges_capped():
    from batho.mcp.graph_builder import build_dual_output

    agent_rows = [{
        "entity_id": "e1", "entity_type": "FUNCTION", "name": "f",
        "file_id": 1, "start_line": 1, "end_line": 1,
    }]
    rels_rows = [
        {"source_id": "e1", "target_id": f"t{i}", "relation_type": "CALLS",
         "metadata_json": "{}", "roles": 0, "confidence": 1.0, "file_id": 1}
        for i in range(600)
    ]
    _, structured = build_dual_output(
        agent_rows, rels_rows, {1: "main.py"},
        response_format="concise", max_tokens=25000,
        total_nodes=1, total_edges=600, artifact_generation=1,
    )
    assert len(structured["graph"]["edges"]) == 500
    assert structured["meta"]["edges_truncated"] is True
    assert structured["meta"]["total_edges"] == 600
