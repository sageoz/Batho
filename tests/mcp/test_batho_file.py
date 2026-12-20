"""Tests for the merged batho_file tool (task-62 / MT-4)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.merged import file as file_module
from batho.mcp.profiles import PROFILE_TOOLS
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.orchestrator.build import BuildOptions, run_build

CORE_PATH = "pkg/core.py"
UTIL_PATH = "pkg/util.py"
UNINDEXED_PATH = "pkg/unindexed.py"
CAP_PATH = "pkg/cap.py"

ENTITY_MODULE = "ent|pkg/core.py::module"
ENTITY_ALPHA = "ent|pkg/core.py::alpha"
ENTITY_ALPHA_CLASS = "ent|pkg/core.py::Alpha"
ENTITY_ZETA = "ent|pkg/core.py::zeta"
ENTITY_NOISE = "ent|pkg/core.py::noise"
ENTITY_STUB = "unresolved:pkg.core@3::Widget"
ENTITY_HELPER = "ent|pkg/util.py::helper"
ENTITY_WIDGET = "ent|pkg/util.py::Widget"
EXTERNAL_JSON = "batho stdlib python python json"

SOURCE_TEXT = "def alpha():\n    return 1\n"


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
            "file_path": CORE_PATH,
            "content_hash": "hash-core",
            "size": 120,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 2,
            "file_path": UTIL_PATH,
            "content_hash": "hash-util",
            "size": 80,
            "is_indexed": True,
            "updated_at": "2026-01-01T01:00:00Z",
        },
        {
            "file_id": 3,
            "file_path": UNINDEXED_PATH,
            "content_hash": "hash-unindexed",
            "size": 10,
            "is_indexed": False,
            "updated_at": "2026-01-01T02:00:00Z",
        },
    ]
    for offset, letter in enumerate(("a", "b", "c", "d", "e", "f")):
        file_rows.append({
            "file_id": 4 + offset,
            "file_path": f"vendor/{letter}/cache.py",
            "content_hash": f"hash-{letter}",
            "size": 10 + offset,
            "is_indexed": True,
            "updated_at": "2026-01-01T03:00:00Z",
        })
    file_rows.append({
        "file_id": 10,
        "file_path": CAP_PATH,
        "content_hash": "hash-cap",
        "size": 1000,
        "is_indexed": True,
        "updated_at": "2026-01-01T04:00:00Z",
    })
    _install_table(root, "file_tracking", file_rows)

    long_metadata = {
        "bsg.category": "code",
        "bsg.domain": "pkg",
        "long_text": "x" * 2100,
    }
    agent_rows = [
        {
            "file_id": 1,
            "entity_id": ENTITY_MODULE,
            "name": "module",
            "entity_type": "MODULE",
            "start_line": 1,
            "end_line": 30,
            "signature": None,
            "is_exported": False,
            "fqn": "pkg.core",
            "metadata_json": None,
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_ZETA,
            "name": "zeta",
            "entity_type": "FUNCTION",
            "start_line": 20,
            "end_line": 22,
            "signature": "def zeta():",
            "is_exported": True,
            "fqn": "pkg.core.zeta",
            "metadata_json": json.dumps({"bsg.category": "code"}),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_STUB,
            "name": "Widget",
            "entity_type": "EXTERNAL_SYMBOL",
            "start_line": 3,
            "end_line": 3,
            "signature": None,
            "is_exported": False,
            "fqn": "pkg.core.Widget",
            "metadata_json": json.dumps({"stub_resolution_state": "pending"}),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_ALPHA,
            "name": "alpha",
            "entity_type": "FUNCTION",
            "start_line": 5,
            "end_line": 7,
            "signature": "def alpha():",
            "is_exported": True,
            "fqn": "pkg.core.alpha",
            "metadata_json": json.dumps(long_metadata),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_ALPHA_CLASS,
            "name": "Alpha",
            "entity_type": "CLASS",
            "start_line": 5,
            "end_line": 6,
            "signature": "class Alpha:",
            "is_exported": True,
            "fqn": "pkg.core.Alpha",
            "metadata_json": json.dumps({"bsg.category": "code"}),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_NOISE,
            "name": "noise",
            "entity_type": "FUNCTION",
            "start_line": 12,
            "end_line": 13,
            "signature": "def noise():",
            "is_exported": False,
            "fqn": "pkg.core.noise",
            "metadata_json": json.dumps({
                "bsg.category": "noise",
                "bsg.noise": True,
                "bsg.quarantined": True,
            }),
        },
        {
            "file_id": 2,
            "entity_id": ENTITY_HELPER,
            "name": "helper",
            "entity_type": "FUNCTION",
            "start_line": 1,
            "end_line": 3,
            "signature": "def helper():",
            "is_exported": True,
            "fqn": "pkg.util.helper",
            "metadata_json": json.dumps({"bsg.category": "code"}),
        },
        {
            "file_id": 2,
            "entity_id": ENTITY_WIDGET,
            "name": "Widget",
            "entity_type": "CLASS",
            "start_line": 5,
            "end_line": 10,
            "signature": "class Widget:",
            "is_exported": True,
            "fqn": "pkg.util.Widget",
            "metadata_json": None,
        },
    ]
    for idx in range(1, 2004):
        agent_rows.append({
            "file_id": 10,
            "entity_id": f"ent|pkg/cap.py::e{idx:04d}",
            "name": f"e{idx:04d}",
            "entity_type": "FUNCTION",
            "start_line": idx,
            "end_line": idx,
            "signature": None,
            "is_exported": False,
            "fqn": f"pkg.cap.e{idx:04d}",
            "metadata_json": None,
        })
    _install_table(root, "agent_views", agent_rows)

    storage_rows = [
        {
            "file_id": 1,
            "entity_id": ENTITY_ALPHA,
            "raw_content": "later",
            "raw_bytes": None,
            "leading_ws": "",
            "trailing_ws": "",
            "ast_node_type": "function_definition",
            "parent_id": "parent-later",
            "start_byte": 10,
            "end_byte": 15,
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_ALPHA,
            "raw_content": SOURCE_TEXT,
            "raw_bytes": None,
            "leading_ws": "",
            "trailing_ws": "\n",
            "ast_node_type": "function_definition",
            "parent_id": "parent-alpha",
            "start_byte": 0,
            "end_byte": len(SOURCE_TEXT.encode("utf-8")),
        },
        {
            "file_id": 1,
            "entity_id": ENTITY_ALPHA_CLASS,
            "raw_content": "class Alpha:\n    pass\n",
            "raw_bytes": None,
            "leading_ws": "",
            "trailing_ws": "",
            "ast_node_type": "class_definition",
            "parent_id": "parent-alpha",
            "start_byte": 0,
            "end_byte": 23,
        },
    ]
    _install_table(root, "storage_views", storage_rows)

    rel_rows = [
        {
            "file_id": 1,
            "source_id": ENTITY_MODULE,
            "target_id": ENTITY_ALPHA,
            "relation_type": "CONTAINS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_ALPHA,
            "target_id": ENTITY_ALPHA_CLASS,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_ALPHA,
            "target_id": ENTITY_HELPER,
            "relation_type": "CALLS",
            "metadata_json": json.dumps({"line_number": 7}),
            "roles": 0,
            "confidence": 0.9,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_ALPHA,
            "target_id": ENTITY_WIDGET,
            "relation_type": "READS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 0.4,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_ZETA,
            "target_id": ENTITY_HELPER,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 0.2,
        },
        {
            "file_id": 1,
            "source_id": ENTITY_ALPHA,
            "target_id": EXTERNAL_JSON,
            "relation_type": "IMPORTS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 1.0,
        },
        {
            "file_id": 2,
            "source_id": ENTITY_HELPER,
            "target_id": ENTITY_ALPHA,
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 0,
            "confidence": 0.8,
        },
    ]
    _install_table(root, "rels_views", rel_rows)

    manifest_rows = [
        {
            "scope": "workspace",
            "manager": "pip",
            "name": "root-pkg",
            "version": "1.0",
            "kind": "primary",
            "source_file": "pyproject.toml",
            "manifest_dir": ".",
            "language": "python",
            "content_hash": "h-root",
        },
        {
            "scope": "workspace",
            "manager": "pip",
            "name": "pkg-pkg",
            "version": "0.5",
            "kind": "subproject",
            "source_file": "pkg/pyproject.toml",
            "manifest_dir": "pkg",
            "language": "python",
            "content_hash": "h-pkg",
        },
        {
            "scope": "workspace",
            "manager": "pip",
            "name": "other-pkg",
            "version": "0.1",
            "kind": "subproject",
            "source_file": "other/pyproject.toml",
            "manifest_dir": "other",
            "language": "python",
            "content_hash": "h-other",
        },
        {
            "scope": "dependency",
            "manager": "pip",
            "name": "requests",
            "version": "2.0",
            "kind": "runtime",
            "source_file": "pkg/requirements.txt",
            "manifest_dir": "pkg",
            "language": "python",
            "content_hash": "h-req",
        },
        {
            "scope": "dependency",
            "manager": "pip",
            "name": "click",
            "version": "8.0",
            "kind": "runtime",
            "source_file": "pkg/requirements.txt",
            "manifest_dir": "pkg",
            "language": "python",
            "content_hash": "h-click",
        },
        {
            "scope": "dependency",
            "manager": "pip",
            "name": "pytest",
            "version": "7.0",
            "kind": "dev",
            "source_file": "requirements.txt",
            "manifest_dir": ".",
            "language": "python",
            "content_hash": "h-pytest",
        },
    ]
    _install_table(root, "workspace_manifests", manifest_rows)


@pytest.fixture(scope="module")
def file_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("batho_file") / "repo"
    root.mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / CORE_PATH).write_text(
        "def alpha():\n    return 1\n", encoding="utf-8"
    )
    (root / UTIL_PATH).write_text(
        "def helper():\n    return 2\n", encoding="utf-8"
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
    assert file_module.TOOL_NAMES == ("batho_file",)


@pytest.mark.asyncio
async def test_file_dossier_core_fields_and_entities(
    tmp_path: Path, file_repo: Path
):
    app = _make_app(tmp_path, file_repo)
    res = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CORE_PATH}
    )
    assert not res.is_error
    sc = res.structured_content
    assert sc["file"] == {
        "file_id": 1,
        "file_path": CORE_PATH,
        "content_hash": "hash-core",
        "size": 120,
        "updated_at": "2026-01-01T00:00:00Z",
        "language": "python",
    }
    entities = sc["entities"]
    assert sc["entities_truncated"] is False
    assert [node["id"] for node in entities] == [
        ENTITY_MODULE,
        ENTITY_STUB,
        ENTITY_ALPHA_CLASS,
        ENTITY_ALPHA,
        ENTITY_NOISE,
        ENTITY_ZETA,
    ]
    assert all(node["file"] == CORE_PATH for node in entities)
    assert [node["start_line"] for node in entities] == [1, 3, 5, 5, 12, 20]
    by_id = {node["id"]: node for node in entities}
    assert by_id[ENTITY_STUB]["type"] == "EXTERNAL_SYMBOL"
    assert by_id[ENTITY_NOISE]["metadata"]["bsg.quarantined"] is True
    alpha = by_id[ENTITY_ALPHA]
    assert alpha["metadata"]["bsg.domain"] == "pkg"
    assert "long_text" in alpha["metadata_truncated"]
    assert "source" not in alpha
    citations = sc["citations"]
    assert citations == [
        {
            "entity_id": node["id"],
            "file": CORE_PATH,
            "start_line": node["start_line"],
            "end_line": node["end_line"],
        }
        for node in entities
    ]
    meta = sc["meta"]
    assert meta["repo"] == "sample"
    assert meta["resolved_via"] == "explicit"
    assert isinstance(meta["artifact_generation"], int)
    assert meta["entities_total"] == 6
    assert meta["entities_returned"] == 6
    assert meta["entities_truncated"] is False
    assert meta["pagination"]["total"] == 6
    assert meta["pagination"]["truncated"] is False
    assert CORE_PATH in res.content[0].text


@pytest.mark.asyncio
async def test_path_normalization_and_traversal_rejection(
    tmp_path: Path, file_repo: Path
):
    app = _make_app(tmp_path, file_repo)
    for path in ("./pkg/core.py", "pkg\\core.py", "pkg//core.py"):
        res = await app.call_tool("batho_file", {"repo": "sample", "file_path": path})
        assert not res.is_error, path
        assert res.structured_content["file"]["file_path"] == CORE_PATH

    for path in ("../etc/passwd", "/etc/passwd", "pkg/../core.py", "C:/x.py"):
        res = await app.call_tool("batho_file", {"repo": "sample", "file_path": path})
        assert res.is_error, path
        assert res.structured_content["error_type"] == "client_error"

    empty = await app.call_tool("batho_file", {"repo": "sample", "file_path": "  "})
    assert empty.is_error
    assert empty.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_missing_file_not_found_with_suffix_matches(
    tmp_path: Path, file_repo: Path
):
    app = _make_app(tmp_path, file_repo)
    first = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": "cache.py"}
    )
    assert first.is_error
    sc = first.structured_content
    assert sc["error_type"] == "client_error"
    details = sc["details"]
    assert details["code"] == "FILE_NOT_FOUND"
    assert details["error_code"] == "FILE_NOT_FOUND"
    matches = details["matches"]
    assert matches == [
        "vendor/a/cache.py",
        "vendor/b/cache.py",
        "vendor/c/cache.py",
        "vendor/d/cache.py",
        "vendor/e/cache.py",
    ]
    assert details["nearest_matches"] == matches
    second = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": "cache.py"}
    )
    assert second.structured_content == sc

    missing = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": "nothing.py"}
    )
    assert missing.is_error
    assert missing.structured_content["details"]["matches"] == []


@pytest.mark.asyncio
async def test_metadata_fields_and_source_flags(tmp_path: Path, file_repo: Path):
    app = _make_app(tmp_path, file_repo)
    filtered = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "metadata_keys": ["bsg.domain"],
        },
    )
    assert not filtered.is_error
    by_id = {n["id"]: n for n in filtered.structured_content["entities"]}
    assert by_id[ENTITY_ALPHA]["metadata"] == {"bsg.domain": "pkg"}
    assert "metadata_truncated" not in by_id[ENTITY_ALPHA]

    no_meta = await app.call_tool(
        "batho_file",
        {"repo": "sample", "file_path": CORE_PATH, "include_metadata": False},
    )
    assert not no_meta.is_error
    assert all(n["metadata"] == {} for n in no_meta.structured_content["entities"])

    projected = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "fields": ["id", "name", "start_line"],
        },
    )
    assert not projected.is_error
    for node in projected.structured_content["entities"]:
        assert set(node) == {"id", "name", "start_line"}

    projected_meta = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "fields": ["id", "metadata.bsg.category"],
        },
    )
    assert not projected_meta.is_error
    for node in projected_meta.structured_content["entities"]:
        assert set(node) == {"id", "metadata"}
        assert set(node["metadata"]) <= {"bsg.category"}

    default_source = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CORE_PATH}
    )
    assert not default_source.is_error
    assert all("source" not in n for n in default_source.structured_content["entities"])

    with_source = await app.call_tool(
        "batho_file",
        {"repo": "sample", "file_path": CORE_PATH, "include_source": True},
    )
    assert not with_source.is_error
    by_id = {n["id"]: n for n in with_source.structured_content["entities"]}
    source = by_id[ENTITY_ALPHA]["source"]
    assert source["raw_content"] == SOURCE_TEXT
    assert source["original_chars"] == len(SOURCE_TEXT)
    assert source["truncated"] is False
    assert source["start_byte"] == 0
    assert source["parent_id"] == "parent-alpha"
    assert by_id[ENTITY_ZETA]["source"] is None

    truncated = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "include_source": True,
            "max_source_chars": 5,
        },
    )
    assert not truncated.is_error
    truncated_alpha = {
        n["id"]: n for n in truncated.structured_content["entities"]
    }[ENTITY_ALPHA]
    assert truncated_alpha["source"]["raw_content"] == SOURCE_TEXT[:5]
    assert truncated_alpha["source"]["truncated"] is True

    bad = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "max_source_chars": -1,
        },
    )
    assert bad.is_error
    assert bad.structured_content["error_type"] == "client_error"

    bad_fields = await app.call_tool(
        "batho_file",
        {"repo": "sample", "file_path": CORE_PATH, "fields": ["not_a_field"]},
    )
    assert bad_fields.is_error
    assert bad_fields.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_internal_edges_cross_file_refs_and_filters(
    tmp_path: Path, file_repo: Path
):
    app = _make_app(tmp_path, file_repo)
    default = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CORE_PATH}
    )
    assert not default.is_error
    sc = default.structured_content
    internal = sc["internal_edges"]
    assert [(e["relation_type"], e["source"], e["target"]) for e in internal] == [
        ("CALLS", ENTITY_ALPHA, ENTITY_ALPHA_CLASS),
        ("CONTAINS", ENTITY_MODULE, ENTITY_ALPHA),
    ]
    internal_keys = [
        (e["relation_type"], e["source"], e["target"]) for e in internal
    ]
    assert internal_keys == sorted(internal_keys)

    cross = sc["cross_file_refs"]
    assert cross is not None
    cross_keys = [(e["relation_type"], e["source"], e["target"]) for e in cross]
    assert cross_keys == sorted(cross_keys)
    assert ("CALLS", ENTITY_ALPHA, ENTITY_HELPER) in cross_keys
    assert ("READS", ENTITY_ALPHA, ENTITY_WIDGET) in cross_keys
    assert ("CALLS", ENTITY_ZETA, ENTITY_HELPER) in cross_keys
    assert all(e["target_file"] == UTIL_PATH for e in cross)
    helper_edge = next(
        e for e in cross if e["source"] == ENTITY_ALPHA and e["target"] == ENTITY_HELPER
    )
    assert helper_edge["metadata"] == {"line_number": 7}
    assert round(helper_edge["confidence"], 3) == 0.9

    disabled = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "include_cross_file_refs": False,
        },
    )
    assert not disabled.is_error
    assert disabled.structured_content["cross_file_refs"] is None
    assert disabled.structured_content["meta"]["cross_file_refs_count"] is None

    typed = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "relation_types": ["calls"],
        },
    )
    assert not typed.is_error
    assert [e["relation_type"] for e in typed.structured_content["internal_edges"]] == [
        "CALLS"
    ]
    assert all(
        e["relation_type"] == "CALLS"
        for e in typed.structured_content["cross_file_refs"]
    )
    for cell in typed.structured_content["connectivity"]["depends_on"]:
        assert set(cell["relations"]) == {"CALLS"}

    confidence = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "min_confidence": 0.5,
        },
    )
    assert not confidence.is_error
    filtered_cross = confidence.structured_content["cross_file_refs"]
    assert [(e["source"], e["target"]) for e in filtered_cross] == [
        (ENTITY_ALPHA, ENTITY_HELPER)
    ]

    bad_types = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "relation_types": ["CALLS", ""],
        },
    )
    assert bad_types.is_error
    assert bad_types.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_connectivity_directions_and_external(tmp_path: Path, file_repo: Path):
    app = _make_app(tmp_path, file_repo)
    both = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CORE_PATH}
    )
    assert not both.is_error
    connectivity = both.structured_content["connectivity"]
    assert connectivity is not None
    assert connectivity["depends_on"] == [
        {
            "file": UTIL_PATH,
            "relations": {
                "CALLS": {
                    "count": 2,
                    "max_confidence": 0.9,
                    "via": ["helper"],
                },
                "READS": {
                    "count": 1,
                    "max_confidence": 0.4,
                    "via": ["Widget"],
                },
            },
        }
    ]
    assert connectivity["depended_on_by"] == [
        {
            "file": UTIL_PATH,
            "relations": {
                "CALLS": {
                    "count": 1,
                    "max_confidence": 0.8,
                    "via": ["helper"],
                }
            },
        }
    ]
    assert connectivity["external"] == {
        "stdlib": ["json"],
        "packages": [],
        "unresolved_count": 0,
    }
    assert connectivity["stats"]["outgoing_files"] == 1
    assert connectivity["stats"]["incoming_files"] == 1
    assert connectivity["stats"]["unresolved_stubs"] == 0
    assert isinstance(connectivity["stats"]["artifact_generation"], int)
    assert "### External" not in both.content[0].text

    external = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "include_external": True,
        },
    )
    assert not external.is_error
    assert "stdlib: json" in external.content[0].text

    outgoing = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "relation_direction": "outgoing",
        },
    )
    assert not outgoing.is_error
    out_conn = outgoing.structured_content["connectivity"]
    assert out_conn["depends_on"]
    assert out_conn["depended_on_by"] == []
    assert out_conn["stats"]["incoming_files"] == 0

    incoming = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "relation_direction": "incoming",
        },
    )
    assert not incoming.is_error
    in_conn = incoming.structured_content["connectivity"]
    assert in_conn["depends_on"] == []
    assert in_conn["depended_on_by"]
    assert in_conn["stats"]["outgoing_files"] == 0

    disabled = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "include_connectivity": False,
        },
    )
    assert not disabled.is_error
    assert disabled.structured_content["connectivity"] is None

    for args in (
        {"relation_direction": "sideways"},
        {"min_confidence": -0.1},
        {"min_confidence": 1.5},
        {"response_format": "verbose"},
    ):
        bad = await app.call_tool(
            "batho_file",
            {"repo": "sample", "file_path": CORE_PATH, **args},
        )
        assert bad.is_error, args
        assert bad.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_manifest_context_longest_ancestor_and_missing_table(
    tmp_path: Path, file_repo: Path
):
    app = _make_app(tmp_path, file_repo)
    res = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CORE_PATH}
    )
    assert not res.is_error
    manifests = res.structured_content["manifest_context"]
    assert manifests is not None
    assert all(set(item) == set(file_module._MANIFEST_KEYS) for item in manifests)
    assert [(m["manifest_dir"], m["source_file"], m["name"]) for m in manifests] == [
        ("pkg", "pkg/pyproject.toml", "pkg-pkg"),
        ("pkg", "pkg/requirements.txt", "click"),
        ("pkg", "pkg/requirements.txt", "requests"),
        (".", "pyproject.toml", "root-pkg"),
        (".", "requirements.txt", "pytest"),
    ]

    legacy = tmp_path / "legacy_repo"
    shutil.copytree(file_repo, legacy)
    artifact_dir = legacy / ".batho" / "artifact"
    meta_path = artifact_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    active = meta.setdefault("active_files", {})
    removed: list[str] = []
    for logical in ("workspace_manifests", "rels_views", "storage_views"):
        filename = active.pop(logical, None)
        if filename:
            removed.append(filename)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    for filename in removed:
        path = artifact_dir / filename
        if path.exists():
            path.unlink()
    manifests_path = artifact_dir / "workspace_manifests.ipc"
    if manifests_path.exists():
        manifests_path.unlink()

    legacy_app = _make_app(tmp_path, legacy, repo_name="legacy")
    degraded = await legacy_app.call_tool(
        "batho_file",
        {
            "repo": "legacy",
            "file_path": CORE_PATH,
            "include_source": True,
            "include_cross_file_refs": True,
            "include_connectivity": True,
        },
    )
    assert not degraded.is_error
    sc = degraded.structured_content
    assert sc["manifest_context"] is None
    assert len(sc["entities"]) == 6
    assert all(n.get("source") is None for n in sc["entities"])
    assert sc["internal_edges"] == []
    assert sc["cross_file_refs"] == []
    assert sc["connectivity"]["depends_on"] == []
    assert sc["connectivity"]["depended_on_by"] == []
    assert len(sc["citations"]) == 6


@pytest.mark.asyncio
async def test_entities_cap_2000(tmp_path: Path, file_repo: Path):
    app = _make_app(tmp_path, file_repo)
    res = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": CAP_PATH}
    )
    assert not res.is_error
    sc = res.structured_content
    entities = sc["entities"]
    assert len(entities) == 2000
    assert sc["entities_truncated"] is True
    assert len(sc["citations"]) == 2000
    assert entities[0]["start_line"] == 1
    assert entities[-1]["start_line"] == 2000
    assert sc["meta"]["entities_total"] == 2003
    assert sc["meta"]["entities_returned"] == 2000
    assert sc["meta"]["entities_truncated"] is True
    pagination = sc["meta"]["pagination"]
    assert pagination == {
        "limit": 2000,
        "offset": 0,
        "total": 2003,
        "next_offset": 2000,
        "truncated": True,
    }
    assert "Truncated at 2000 entities." in res.content[0].text


@pytest.mark.asyncio
async def test_unindexed_file_shape(tmp_path: Path, file_repo: Path):
    app = _make_app(tmp_path, file_repo)
    res = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": UNINDEXED_PATH}
    )
    assert not res.is_error
    sc = res.structured_content
    assert sc["file"] == {"file_path": UNINDEXED_PATH, "indexed": False}
    assert sc["entities"] == []
    assert sc["entities_truncated"] is False
    assert sc["citations"] == []
    assert "Indexed: false" in res.content[0].text


@pytest.mark.asyncio
async def test_schema_descriptor_and_profile_registration(
    tmp_path: Path, file_repo: Path
):
    harness = _make_app(tmp_path, file_repo, profile="harness")
    tools = await harness.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_file" in tool_map
    tool = tool_map["batho_file"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_file"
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
        "file_path",
        "repo",
        "include_cross_file_refs",
        "include_connectivity",
        "include_metadata",
        "metadata_keys",
        "fields",
        "relation_direction",
        "include_external",
        "relation_types",
        "min_confidence",
        "include_source",
        "max_source_chars",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props

    validator = Draft202012Validator(tool.output_schema)
    payloads: list[dict[str, Any]] = []
    for args in (
        {"repo": "sample", "file_path": CORE_PATH},
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "include_source": True,
            "include_cross_file_refs": False,
            "include_connectivity": False,
        },
        {
            "repo": "sample",
            "file_path": CORE_PATH,
            "fields": ["id", "name"],
        },
        {"repo": "sample", "file_path": UNINDEXED_PATH},
    ):
        res = await harness.call_tool("batho_file", args)
        assert not res.is_error, args
        payloads.append(res.structured_content)
    for payload in payloads:
        errors = sorted(
            validator.iter_errors(payload), key=lambda e: list(e.path)
        )
        assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)

    err = await harness.call_tool(
        "batho_file", {"repo": "sample", "file_path": "missing.py"}
    )
    assert err.is_error
    err_errors = sorted(
        validator.iter_errors(err.structured_content), key=lambda e: list(e.path)
    )
    assert not err_errors, "\n".join(f"{list(e.path)}: {e.message}" for e in err_errors)

    assert "batho_file" in PROFILE_TOOLS["harness"]
    assert "batho_file" in PROFILE_TOOLS["harness-apply"]
    assert "batho_file" in PROFILE_TOOLS["all"]
    assert "batho_file" not in PROFILE_TOOLS["default"]

    for profile in ("harness-apply", "all"):
        app = _make_app(tmp_path, file_repo, profile=profile)
        names = {t.name for t in await app.list_tools()}
        assert "batho_file" in names

    default_app = _make_app(tmp_path, file_repo, profile="default")
    default_names = {t.name for t in await default_app.list_tools()}
    assert "batho_file" not in default_names


@pytest.mark.asyncio
async def test_determinism_and_no_writes(tmp_path: Path, file_repo: Path):
    app = _make_app(tmp_path, file_repo)
    before = _snapshot(file_repo)
    args = {
        "repo": "sample",
        "file_path": CORE_PATH,
        "include_source": True,
        "include_cross_file_refs": True,
        "include_connectivity": True,
        "include_metadata": True,
        "include_external": True,
        "response_format": "detailed",
    }
    first = await app.call_tool("batho_file", args)
    assert not first.is_error
    second = await app.call_tool("batho_file", args)
    assert not second.is_error
    after = _snapshot(file_repo)
    assert after == before
    assert second.structured_content == first.structured_content
    assert second.content[0].text == first.content[0].text
    canonical_first = json.dumps(
        first.structured_content, sort_keys=True, ensure_ascii=False
    )
    canonical_second = json.dumps(
        second.structured_content, sort_keys=True, ensure_ascii=False
    )
    assert canonical_first == canonical_second
