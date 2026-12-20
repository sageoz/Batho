"""Tests for the merged batho_entity tool (task-61 / MT-3)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.merged import entity as entity_module
from batho.mcp.profiles import PROFILE_TOOLS
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build
from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

ENTITY_CORE = "ent|alpha/core.py::AlphaCore"
ENTITY_RUN = "ent|alpha/core.py::run"
ENTITY_DUP_ALPHA = "ent|alpha/core.py::duplicate_name"
ENTITY_DUP_BETA = "ent|beta/util.py::duplicate_name"
ENTITY_HELPER = "ent|beta/util.py::helper"
ENTITY_STUB = "unresolved:alpha/core.py::AlphaCore"
ENTITY_GAMMA = "ent|beta/extra.py::gamma_fn"

SOURCE_TEXT = (
    "class AlphaCore:\n"
    "    def run(self) -> int:\n"
    "        return 1\n"
)


def _install_table(root: Path, logical_name: str, rows: list[dict[str, Any]]) -> None:
    artifact_dir = root / ".batho" / "artifact"
    meta_path = artifact_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    active = meta.setdefault("active_files", {})
    filename = active.get(logical_name)
    if not filename:
        if logical_name in {"communities", "workspace_manifests"}:
            filename = f"{logical_name}.ipc"
        else:
            filename = f"{logical_name}.v{int(meta.get('generation') or 1) + 1}.ipc"
        active[logical_name] = filename
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    write_simple_ipc(rows, ALL_SCHEMAS[logical_name], artifact_dir / filename)


def _install_synthetic_tables(root: Path) -> None:
    file_rows = [
        {
            "file_id": 1,
            "file_path": "alpha/core.py",
            "content_hash": "hash-core",
            "size": len(SOURCE_TEXT),
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 2,
            "file_path": "beta/util.py",
            "content_hash": "hash-util",
            "size": 40,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 3,
            "file_path": "beta/extra.py",
            "content_hash": "hash-extra",
            "size": 20,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
    ]
    _install_table(root, "file_tracking", file_rows)

    long_metadata = {
        "bsg.category": "code",
        "bsg.domain": "core",
        "bsg.language": "python",
        "long_text": "x" * 2100,
    }
    agent_rows = [
        {
            "file_id": 1,
            "entity_id": ENTITY_CORE,
            "name": "AlphaCore",
            "entity_type": "CLASS",
            "start_line": 1,
            "end_line": 10,
            "signature": "class AlphaCore:",
            "is_exported": True,
            "fqn": "alpha.core.AlphaCore",
            "metadata_json": json.dumps(long_metadata),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_RUN,
            "name": "run",
            "entity_type": "METHOD",
            "start_line": 3,
            "end_line": 5,
            "signature": "def run(self) -> int:",
            "is_exported": True,
            "fqn": "alpha.core.AlphaCore.run",
            "metadata_json": json.dumps({"bsg.category": "code"}),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_DUP_ALPHA,
            "name": "duplicate_name",
            "entity_type": "FUNCTION",
            "start_line": 12,
            "end_line": 14,
            "signature": "def duplicate_name():",
            "is_exported": True,
            "fqn": "alpha.core.duplicate_name",
            "metadata_json": None,
        },
        {
            "file_id": 2,
            "entity_id": ENTITY_DUP_BETA,
            "name": "duplicate_name",
            "entity_type": "FUNCTION",
            "start_line": 2,
            "end_line": 4,
            "signature": "def duplicate_name():",
            "is_exported": True,
            "fqn": "beta.util.duplicate_name",
            "metadata_json": None,
        },
        {
            "file_id": 2,
            "entity_id": ENTITY_HELPER,
            "name": "helper",
            "entity_type": "FUNCTION",
            "start_line": 6,
            "end_line": 8,
            "signature": "def helper():",
            "is_exported": True,
            "fqn": "beta.util.helper",
            "metadata_json": json.dumps({"bsg.category": "util"}),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_STUB,
            "name": "AlphaCore",
            "entity_type": "EXTERNAL_SYMBOL",
            "start_line": 1,
            "end_line": 1,
            "signature": None,
            "is_exported": False,
            "fqn": "alpha.core.AlphaCore",
            "metadata_json": json.dumps({"stub_resolution_state": "pending"}),
        },
        {
            "file_id": 3,
            "entity_id": ENTITY_GAMMA,
            "name": "gamma_fn",
            "entity_type": "FUNCTION",
            "start_line": 1,
            "end_line": 3,
            "signature": "def gamma_fn():",
            "is_exported": False,
            "fqn": "beta.extra.gamma_fn",
            "metadata_json": None,
        },
    ]
    _install_table(root, "agent_views", agent_rows)

    storage_rows = [
        {
            "file_id": 1,
            "entity_id": ENTITY_CORE,
            "raw_content": "class AlphaCore: pass",
            "raw_bytes": None,
            "leading_ws": "",
            "trailing_ws": "",
            "ast_node_type": "class_definition",
            "parent_id": "parent-later",
            "start_byte": 10,
            "end_byte": 21,
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_CORE,
            "raw_content": SOURCE_TEXT,
            "raw_bytes": None,
            "leading_ws": "",
            "trailing_ws": "\n",
            "ast_node_type": "class_definition",
            "parent_id": "parent-core",
            "start_byte": 0,
            "end_byte": len(SOURCE_TEXT.encode("utf-8")),
        },
    ]
    _install_table(root, "storage_views", storage_rows)

    rel_rows: list[dict[str, Any]] = []
    for idx in range(205):
        rel_rows.append({
            "file_id": 1,
            "source_id": ENTITY_CORE,
            "target_id": f"ent|target::{idx:03d}",
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        })
    rel_rows.extend([
        {
            "file_id": 2,
            "source_id": ENTITY_HELPER,
            "target_id": ENTITY_CORE,
            "relation_type": "IMPORTS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_CORE,
            "target_id": ENTITY_HELPER,
            "relation_type": "USES",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 2,
            "source_id": ENTITY_HELPER,
            "target_id": ENTITY_DUP_BETA,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_RUN,
            "target_id": ENTITY_HELPER,
            "relation_type": "IMPORTS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
    ])
    _install_table(root, "rels_views", rel_rows)

    community_rows = [
        {
            "community_id": 0,
            "name": "core-parent",
            "entity_count": 2,
            "file_count": 2,
            "top_entities": ["AlphaCore", "helper"],
            "description": "parent",
            "file_paths": ["alpha/core.py", "beta/util.py"],
            "member_entity_ids": [ENTITY_CORE, ENTITY_HELPER],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "Core Parent",
            "parent_id": None,
            "level": 0,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        },
        {
            "community_id": 1,
            "name": "alpha-leaf",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": ["AlphaCore"],
            "description": "leaf",
            "file_paths": ["alpha/core.py"],
            "member_entity_ids": [ENTITY_CORE],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "Heuristic Alpha",
            "parent_id": 0,
            "level": 1,
            "llm_label": "LLM Alpha",
            "label_source": "agent:test",
            "label_input_hash": None,
            "label_model": "test-model",
        },
        {
            "community_id": 2,
            "name": "alpha-absorbed",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": ["AlphaCore"],
            "description": "absorbed",
            "file_paths": ["alpha/core.py"],
            "member_entity_ids": [ENTITY_CORE],
            "is_singleton": False,
            "absorbed_into": 1,
            "heuristic_label": "Absorbed Leaf",
            "parent_id": 0,
            "level": 1,
            "llm_label": "Absorbed",
            "label_source": "agent:old",
            "label_input_hash": None,
            "label_model": "old-model",
        },
        {
            "community_id": 3,
            "name": "alpha-second-leaf",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": ["AlphaCore"],
            "description": "second leaf",
            "file_paths": ["alpha/core.py"],
            "member_entity_ids": [ENTITY_CORE],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "Second Leaf",
            "parent_id": 0,
            "level": 1,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        },
        {
            "community_id": 4,
            "name": "util-singleton",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": ["helper"],
            "description": "singleton",
            "file_paths": ["beta/util.py"],
            "member_entity_ids": [ENTITY_HELPER],
            "is_singleton": True,
            "absorbed_into": None,
            "heuristic_label": "Util Helpers",
            "parent_id": None,
            "level": 1,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        },
    ]
    _install_table(root, "communities", community_rows)

    run_rows = [
        {
            "run_uuid": "run-1",
            "schema_version": "batho-bundle.v1",
            "started_at": "2026-01-01T00:00:00Z",
            "completed_at": "2026-01-01T00:01:00Z",
            "status": "completed",
            "git_commit": "abc123",
            "git_branch": "main",
            "root_path": str(root),
            "entity_count": len(agent_rows),
            "rel_count": len(rel_rows),
            "file_count": len(file_rows),
            "duration_ms": 1000,
            "error_message": None,
        },
        {
            "run_uuid": "patch_2",
            "schema_version": "batho-bundle.v1",
            "started_at": "2026-01-02T00:00:00Z",
            "completed_at": "2026-01-02T00:01:00Z",
            "status": "completed",
            "git_commit": "def456",
            "git_branch": "main",
            "root_path": str(root),
            "entity_count": len(agent_rows),
            "rel_count": len(rel_rows),
            "file_count": len(file_rows),
            "duration_ms": 500,
            "error_message": None,
        },
    ]
    _install_table(root, "runs", run_rows)

    changelog_rows: list[dict[str, Any]] = []
    for idx in range(4):
        changelog_rows.append({
            "run_uuid": "run-1",
            "base_run_uuid": None,
            "file_id": 1,
            "file_path": "alpha/core.py",
            "entity_id": ENTITY_CORE,
            "entity_name": "AlphaCore",
            "entity_type": "CLASS",
            "change_kind": "added",
            "changed_fields": ["signature"],
            "old_hash": f"r1-{idx}",
            "new_hash": "h",
        })
    for idx in range(12):
        changelog_rows.append({
            "run_uuid": "patch_2",
            "base_run_uuid": "run-1",
            "file_id": 1,
            "file_path": "alpha/core.py",
            "entity_id": ENTITY_CORE,
            "entity_name": "AlphaCore",
            "entity_type": "CLASS",
            "change_kind": "modified",
            "changed_fields": ["signature"],
            "old_hash": f"p2-{idx}",
            "new_hash": f"p2-new-{idx}",
        })
    for idx in range(2):
        changelog_rows.append({
            "run_uuid": "patch_2",
            "base_run_uuid": "run-1",
            "file_id": 2,
            "file_path": "beta/util.py",
            "entity_id": ENTITY_HELPER,
            "entity_name": "helper",
            "entity_type": "FUNCTION",
            "change_kind": "modified",
            "changed_fields": ["signature"],
            "old_hash": f"h-{idx}",
            "new_hash": f"h-new-{idx}",
        })
    _install_table(root, "file_changelog", changelog_rows)


@pytest.fixture(scope="module")
def entity_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("batho_entity") / "repo"
    root.mkdir(parents=True)
    (root / "alpha").mkdir()
    (root / "beta").mkdir()
    (root / "alpha" / "core.py").write_text(SOURCE_TEXT, encoding="utf-8")
    (root / "beta" / "util.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Build failed: {result.warnings}"
    _install_synthetic_tables(root)
    return root


def _make_app(
    tmp_path: Path,
    repo: Path,
    *,
    repo_name: str = "sample",
    profile: str = "harness",
) -> Any:
    cfg = tmp_path / f"repos-{repo_name}-{profile}.json"
    RepoRegistry(config_path=cfg).add(repo_name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False, "store_path": str(tmp_path / "sessions.db")},
    )


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        result[str(path.relative_to(root))] = (
            len(data),
            hashlib.sha256(data).hexdigest(),
        )
    return result


def test_tool_names_contract():
    assert entity_module.TOOL_NAMES == ("batho_entity",)


@pytest.mark.asyncio
async def test_resolve_by_id_and_unique_name(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    by_id = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": ENTITY_CORE}
    )
    assert not by_id.is_error
    payload = by_id.structured_content
    assert payload["node"]["id"] == ENTITY_CORE
    assert payload["node"]["name"] == "AlphaCore"
    assert payload["node"]["type"] == "CLASS"
    assert payload["node"]["file"] == "alpha/core.py"
    assert payload["node"]["start_line"] == 1
    assert payload["node"]["end_line"] == 10
    assert payload["node"]["metadata"]["bsg.category"] == "code"
    assert payload["node"]["metadata"]["bsg.domain"] == "core"
    assert "long_text" in payload["node"]["metadata_truncated"]
    assert "source" not in payload["node"]
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["resolved_via"] == "explicit"
    assert isinstance(payload["meta"]["artifact_generation"], int)

    by_name = await app.call_tool(
        "batho_entity", {"repo": "sample", "name": "AlphaCore"}
    )
    assert not by_name.is_error
    assert by_name.structured_content["node"]["id"] == ENTITY_CORE

    scoped = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "name": "AlphaCore", "file_path": "alpha/core.py"},
    )
    assert not scoped.is_error
    assert scoped.structured_content["node"]["id"] == ENTITY_CORE

    filtered_meta = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "metadata_keys": ["bsg.domain"],
        },
    )
    assert not filtered_meta.is_error
    assert filtered_meta.structured_content["node"]["metadata"] == {"bsg.domain": "core"}
    assert "metadata_truncated" not in filtered_meta.structured_content["node"]

    no_meta = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "entity_id": ENTITY_CORE, "include_metadata": False},
    )
    assert not no_meta.is_error
    assert no_meta.structured_content["node"]["metadata"] == {}


@pytest.mark.asyncio
async def test_resolution_errors_ambiguous_and_not_found(
    tmp_path: Path, entity_repo: Path
):
    app = _make_app(tmp_path, entity_repo)

    ambiguous = await app.call_tool(
        "batho_entity", {"repo": "sample", "name": "duplicate_name"}
    )
    assert ambiguous.is_error
    sc = ambiguous.structured_content
    assert sc["error_type"] == "client_error"
    assert sc["details"]["code"] == "AMBIGUOUS_ENTITY"
    assert sc["details"]["error_code"] == "AMBIGUOUS_ENTITY"
    candidates = sc["details"]["candidates"]
    assert len(candidates) == 2
    assert all(
        set(candidate)
        == {"entity_id", "entity_type", "file", "start_line", "end_line"}
        for candidate in candidates
    )
    assert [c["entity_id"] for c in candidates] == [
        ENTITY_DUP_ALPHA,
        ENTITY_DUP_BETA,
    ]
    assert candidates[0]["file"] == "alpha/core.py"
    assert candidates[1]["file"] == "beta/util.py"

    scoped = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "name": "duplicate_name",
            "file_path": "beta/util.py",
        },
    )
    assert not scoped.is_error
    assert scoped.structured_content["node"]["id"] == ENTITY_DUP_BETA

    typo = await app.call_tool(
        "batho_entity", {"repo": "sample", "name": "duplcate_name"}
    )
    assert typo.is_error
    details = typo.structured_content["details"]
    assert details["code"] == "ENTITY_NOT_FOUND"
    nearest = details["nearest_matches"]
    assert 0 < len(nearest) <= 5
    assert all(
        set(candidate)
        == {"entity_id", "entity_type", "file", "start_line", "end_line"}
        for candidate in nearest
    )
    assert {c["entity_id"] for c in nearest} <= {
        ENTITY_CORE,
        ENTITY_RUN,
        ENTITY_DUP_ALPHA,
        ENTITY_DUP_BETA,
        ENTITY_HELPER,
        ENTITY_GAMMA,
    }

    missing_id = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": "missing-id"}
    )
    assert missing_id.is_error
    sc_id = missing_id.structured_content
    assert sc_id["details"]["code"] == "ENTITY_NOT_FOUND"
    assert len(sc_id["details"]["nearest_matches"]) <= 5

    neither = await app.call_tool("batho_entity", {"repo": "sample"})
    assert neither.is_error
    assert neither.structured_content["error_type"] == "client_error"
    both = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "entity_id": ENTITY_CORE, "name": "AlphaCore"},
    )
    assert both.is_error
    assert both.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_source_present_truncated_and_null(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    res = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "entity_id": ENTITY_CORE, "include_source": True},
    )
    assert not res.is_error
    source = res.structured_content["node"]["source"]
    assert source["raw_content"] == SOURCE_TEXT
    assert source["original_chars"] == len(SOURCE_TEXT)
    assert source["truncated"] is False
    assert source["raw_bytes"] is None
    assert source["leading_ws"] == ""
    assert source["trailing_ws"] == "\n"
    assert source["ast_node_type"] == "class_definition"
    assert source["parent_id"] == "parent-core"
    assert source["start_byte"] == 0
    assert source["end_byte"] == len(SOURCE_TEXT.encode("utf-8"))
    assert SOURCE_TEXT.splitlines()[0] in res.content[0].text

    truncated = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_source": True,
            "max_source_chars": 5,
        },
    )
    assert not truncated.is_error
    src_trunc = truncated.structured_content["node"]["source"]
    assert src_trunc["raw_content"] == SOURCE_TEXT[:5]
    assert src_trunc["original_chars"] == len(SOURCE_TEXT)
    assert src_trunc["truncated"] is True

    no_storage = await app.call_tool(
        "batho_entity",
        {"repo": "sample", "entity_id": ENTITY_RUN, "include_source": True},
    )
    assert not no_storage.is_error
    assert "source" in no_storage.structured_content["node"]
    assert no_storage.structured_content["node"]["source"] is None

    bad = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_source": True,
            "max_source_chars": -1,
        },
    )
    assert bad.is_error
    assert bad.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_relations_cap_order_and_filters(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    res = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": ENTITY_CORE}
    )
    assert not res.is_error
    sc = res.structured_content
    assert len(sc["edges"]) == 200
    assert sc["edges_truncated"] is True
    assert sc["meta"]["edges_total"] == 207
    keys = [
        (e["relation_type"], e["source"], e["target"]) for e in sc["edges"]
    ]
    assert keys == sorted(keys)
    assert all({"source", "target", "relation_type"} <= set(e) for e in sc["edges"])

    excluded = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_relations": False,
        },
    )
    assert not excluded.is_error
    assert excluded.structured_content["edges"] == []
    assert excluded.structured_content["edges_truncated"] is False

    out_edges = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_HELPER,
            "relation_direction": "outgoing",
        },
    )
    assert not out_edges.is_error
    outgoing = out_edges.structured_content["edges"]
    assert outgoing and all(e["source"] == ENTITY_HELPER for e in outgoing)
    out_keys = [(e["relation_type"], e["source"], e["target"]) for e in outgoing]
    assert out_keys == sorted(out_keys)

    in_edges = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_HELPER,
            "relation_direction": "incoming",
        },
    )
    assert not in_edges.is_error
    incoming = in_edges.structured_content["edges"]
    assert incoming and all(e["target"] == ENTITY_HELPER for e in incoming)

    typed = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_HELPER,
            "relation_types": ["imports"],
        },
    )
    assert not typed.is_error
    typed_edges = typed.structured_content["edges"]
    assert typed_edges and all(e["relation_type"] == "IMPORTS" for e in typed_edges)

    bad_dir = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_HELPER,
            "relation_direction": "sideways",
        },
    )
    assert bad_dir.is_error
    assert bad_dir.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_community_lookup_and_fallback(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    res = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": ENTITY_CORE}
    )
    assert not res.is_error
    community = res.structured_content["community"]
    assert community == {
        "community_id": 1,
        "label": "LLM Alpha",
        "label_source": "agent:test",
        "label_model": "test-model",
        "level": 1,
        "parent_id": 0,
        "is_singleton": False,
    }

    disabled = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_community": False,
        },
    )
    assert not disabled.is_error
    assert disabled.structured_content["community"] is None

    no_comm = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": ENTITY_GAMMA}
    )
    assert not no_comm.is_error
    assert no_comm.structured_content["community"] is None


@pytest.mark.asyncio
async def test_history_and_delta_caps(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    default = await app.call_tool(
        "batho_entity", {"repo": "sample", "entity_id": ENTITY_CORE}
    )
    assert not default.is_error
    assert default.structured_content["history"] == []
    assert default.structured_content["delta"] == []

    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_history": True,
            "include_delta": True,
        },
    )
    assert not res.is_error
    sc = res.structured_content
    assert len(sc["history"]) == 10
    assert len(sc["delta"]) == 10
    assert sc["history"][0]["old_hash"] == "p2-11"
    assert sc["history"][-1]["old_hash"] == "p2-2"
    assert sc["delta"][0]["old_hash"] == "p2-11"
    assert sc["delta"][-1]["old_hash"] == "p2-2"
    assert all(row["run_uuid"] == "patch_2" for row in sc["delta"])
    assert all(row["entity_id"] == ENTITY_CORE for row in sc["delta"])

    helper = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_HELPER,
            "include_delta": True,
            "include_history": True,
        },
    )
    assert not helper.is_error
    assert len(helper.structured_content["delta"]) == 2
    assert all(
        row["entity_id"] == ENTITY_HELPER for row in helper.structured_content["delta"]
    )


@pytest.mark.asyncio
async def test_citations_spans_and_determinism(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    args = {
        "repo": "sample",
        "entity_id": ENTITY_CORE,
        "include_source": True,
        "include_history": True,
        "include_delta": True,
        "include_community": True,
        "include_relations": True,
    }
    first = await app.call_tool("batho_entity", args)
    assert not first.is_error
    sc = first.structured_content
    assert sc["citations"] == [
        {
            "entity_id": ENTITY_CORE,
            "file": "alpha/core.py",
            "start_line": 1,
            "end_line": 10,
        }
    ]
    second = await app.call_tool("batho_entity", args)
    assert not second.is_error
    assert second.structured_content == sc
    assert second.content[0].text == first.content[0].text
    canonical_first = json.dumps(sc, sort_keys=True, ensure_ascii=False)
    canonical_second = json.dumps(
        second.structured_content, sort_keys=True, ensure_ascii=False
    )
    assert canonical_first == canonical_second


@pytest.mark.asyncio
async def test_schema_descriptor_and_profile_registration(
    tmp_path: Path, entity_repo: Path
):
    harness = _make_app(tmp_path, entity_repo, profile="harness")
    tools = await harness.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_entity" in tool_map
    tool = tool_map["batho_entity"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_entity"
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "retrieval"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    input_props = tool.parameters["properties"]
    for key in (
        "repo",
        "entity_id",
        "name",
        "file_path",
        "include_metadata",
        "metadata_keys",
        "include_source",
        "max_source_chars",
        "include_relations",
        "relation_direction",
        "relation_types",
        "include_community",
        "include_history",
        "include_delta",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props

    res = await harness.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_source": True,
            "include_history": True,
            "include_delta": True,
        },
    )
    assert not res.is_error
    validator = Draft202012Validator(tool.output_schema)
    errors = sorted(
        validator.iter_errors(res.structured_content), key=lambda e: list(e.path)
    )
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)

    err = await harness.call_tool(
        "batho_entity", {"repo": "sample", "name": "duplicate_name"}
    )
    assert err.is_error
    err_errors = sorted(
        validator.iter_errors(err.structured_content), key=lambda e: list(e.path)
    )
    assert not err_errors, "\n".join(f"{list(e.path)}: {e.message}" for e in err_errors)

    assert "batho_entity" in PROFILE_TOOLS["harness"]
    assert "batho_entity" in PROFILE_TOOLS["harness-apply"]
    assert "batho_entity" in PROFILE_TOOLS["all"]
    assert "batho_entity" not in PROFILE_TOOLS["default"]

    for profile in ("harness-apply", "all"):
        app = _make_app(tmp_path, entity_repo, profile=profile)
        names = {t.name for t in await app.list_tools()}
        assert "batho_entity" in names

    default_app = _make_app(tmp_path, entity_repo, profile="default")
    default_names = {t.name for t in await default_app.list_tools()}
    assert "batho_entity" not in default_names


@pytest.mark.asyncio
async def test_no_writes_on_repo_files(tmp_path: Path, entity_repo: Path):
    app = _make_app(tmp_path, entity_repo)
    before = _snapshot(entity_repo)
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "sample",
            "entity_id": ENTITY_CORE,
            "include_source": True,
            "include_relations": True,
            "include_community": True,
            "include_history": True,
            "include_delta": True,
        },
    )
    assert not res.is_error
    after = _snapshot(entity_repo)
    assert after == before


@pytest.mark.asyncio
async def test_missing_tables_degrade_gracefully(tmp_path: Path, entity_repo: Path):
    legacy = tmp_path / "legacy_repo"
    shutil.copytree(entity_repo, legacy)
    artifact_dir = legacy / ".batho" / "artifact"
    meta_path = artifact_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    active = meta.setdefault("active_files", {})
    removed_files = []
    for logical in (
        "communities",
        "rels_views",
        "storage_views",
        "file_changelog",
        "runs",
    ):
        filename = active.pop(logical, None)
        if filename:
            removed_files.append(filename)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    for filename in removed_files:
        path = artifact_dir / filename
        if path.exists():
            path.unlink()
    communities_path = artifact_dir / "communities.ipc"
    if communities_path.exists():
        communities_path.unlink()

    app = _make_app(tmp_path, legacy, repo_name="legacy")
    res = await app.call_tool(
        "batho_entity",
        {
            "repo": "legacy",
            "name": "AlphaCore",
            "include_source": True,
            "include_relations": True,
            "include_community": True,
            "include_history": True,
            "include_delta": True,
        },
    )
    assert not res.is_error
    sc = res.structured_content
    assert sc["node"]["id"] == ENTITY_CORE
    assert sc["node"]["source"] is None
    assert sc["edges"] == []
    assert sc["edges_truncated"] is False
    assert sc["community"] is None
    assert sc["history"] == []
    assert sc["delta"] == []
    assert sc["citations"] == [
        {
            "entity_id": ENTITY_CORE,
            "file": "alpha/core.py",
            "start_line": 1,
            "end_line": 10,
        }
    ]
