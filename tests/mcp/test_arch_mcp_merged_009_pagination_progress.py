"""ARCH-MCP-MERGED-009 regression: oversized first evidence item advances cursor."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

SEED = "ent|pkg/seed.py::seed_fn"


def _file_row(file_id: int, file_path: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "file_path": file_path,
        "content_hash": f"hash-{file_id}",
        "mtime_ns": None,
        "inode": None,
        "size": 100,
        "is_indexed": True,
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
        "encoding": "utf-8",
    }


def _entity_row(
    file_id: int,
    entity_id: str,
    name: str,
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "name": name,
        "entity_type": "FUNCTION",
        "start_line": 1,
        "end_line": 2,
        "signature": f"def {name}():",
        "content_hash": None,
        "is_exported": False,
        "fqn": name,
        "metadata_json": json.dumps(metadata) if metadata is not None else None,
    }


def _storage_row(file_id: int, entity_id: str, content: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "raw_content": content,
        "raw_bytes": None,
        "leading_ws": "",
        "trailing_ws": "",
        "ast_node_type": "function_definition",
        "parent_id": None,
        "start_byte": 0,
        "end_byte": len(content.encode("utf-8")),
    }


def _write_oversized_artifact(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    write_simple_ipc(
        [_file_row(1, "pkg/seed.py")],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    write_simple_ipc(
        [
            _entity_row(
                1,
                SEED,
                "seed_fn",
                metadata={"bsg.category": "code", "detail": "x" * 5000},
            )
        ],
        ALL_SCHEMAS["agent_views"],
        artifact / "agent_views.v1.ipc",
    )
    write_simple_ipc(
        [_storage_row(1, SEED, "def seed_fn():\n    return 1\n")],
        ALL_SCHEMAS["storage_views"],
        artifact / "storage_views.v1.ipc",
    )
    write_simple_ipc(
        [], ALL_SCHEMAS["rels_views"], artifact / "rels_views.v1.ipc"
    )
    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": 7,
        "active_files": {
            "file_tracking": "file_tracking.v1.ipc",
            "agent_views": "agent_views.v1.ipc",
            "storage_views": "storage_views.v1.ipc",
            "rels_views": "rels_views.v1.ipc",
        },
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return root


def _make_app(tmp_path: Path, repo: Path) -> Any:
    cfg = tmp_path / "repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


@pytest.mark.asyncio
async def test_arch_mcp_merged_009_oversized_first_item_advances_offset(
    tmp_path: Path,
):
    repo = _write_oversized_artifact(tmp_path)
    app = _make_app(tmp_path, repo)
    kwargs = {
        "repo": "sample",
        "scope": {"kind": "entity", "value": SEED},
        "depth": 0,
        "token_budget": 256,
        "include_source": True,
        "include_relations": False,
        "include_community": False,
    }

    first = await app.call_tool("batho_context", kwargs)
    assert not first.is_error, first.content
    data = first.structured_content
    assert len(data["evidence"]) >= 1
    assert data["evidence"][0]["kind"] == "entity"
    assert data["next_offset"] is not None
    assert data["next_offset"] > 0
    assert data["meta"]["returned_evidence"] == len(data["evidence"])

    second = await app.call_tool(
        "batho_context", {**kwargs, "offset": data["next_offset"]}
    )
    assert not second.is_error, second.content
    page2 = second.structured_content
    assert [item["kind"] for item in page2["evidence"]] == ["source"]
    assert page2["next_offset"] is None
