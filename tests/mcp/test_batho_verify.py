"""Tests for task-69 / MT-11: the merged read-only batho_verify tool."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import verify as verify_module
from batho.mcp.profiles import PROFILE_TOOLS
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.orchestrator.build import BuildOptions, run_build

ALPHA_CORE = "ent|alpha/core.py::AlphaCore"
ALPHA_RUN = "ent|alpha/core.py::run"
DUP_ALPHA = "ent|alpha/core.py::duplicate_name"
DUP_BETA = "ent|beta/util.py::duplicate_name"
HELPER = "ent|beta/util.py::helper"
STUB_ALPHA = "unresolved:alpha/core.py::AlphaCore"
STUB_HELPR = "unresolved:beta/util.py::helperr"
STUB_HELP = "unresolved:beta/util.py::help_stub"
STUB_WORKER = "unresolved:zeta/z.py::worker_stub"
STUB_DUP = "unresolved:alpha/core.py::dup_many"
SPAN_ENTITY = "ent|gamma/extra.py::SpanFn"
NULL_LINES = "ent|gamma/extra.py::NullLines"
HALF_NULL = "ent|gamma/extra.py::HalfNull"

DUP_MANY_IDS = [
    "ent|alpha/core.py::dup_a",
    "ent|alpha/core.py::dup_b",
    "ent|alpha/core.py::dup_c",
    "ent|beta/util.py::dup_d",
    "ent|beta/util.py::dup_e",
    "ent|gamma/extra.py::dup_f",
    "ent|gamma/extra.py::dup_g",
    "ent|zeta/z.py::dup_h",
    "ent|zeta/z.py::dup_i",
    "ent|zeta/z.py::dup_j",
    "ent|zeta/z.py::dup_k",
]
WORKER_IDS = [f"ent|zeta/z.py::worker_{index}" for index in range(7)]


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


def _agent_row(
    file_id: int,
    entity_id: str,
    name: str,
    entity_type: str,
    start_line: int | None,
    end_line: int | None,
    *,
    is_exported: bool = True,
    fqn: str | None = None,
    metadata_json: str | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "name": name,
        "entity_type": entity_type,
        "start_line": start_line,
        "end_line": end_line,
        "signature": f"def {name}():",
        "is_exported": is_exported,
        "fqn": fqn or name,
        "metadata_json": metadata_json,
    }


def _install_synthetic_tables(root: Path) -> None:
    file_rows = [
        {
            "file_id": 1,
            "file_path": "alpha/core.py",
            "content_hash": "hash-core",
            "size": 20,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 2,
            "file_path": "beta/util.py",
            "content_hash": "hash-util",
            "size": 20,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 3,
            "file_path": "gamma/extra.py",
            "content_hash": "hash-extra",
            "size": 20,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "file_id": 4,
            "file_path": "zeta/z.py",
            "content_hash": "hash-zeta",
            "size": 20,
            "is_indexed": True,
            "updated_at": "2026-01-01T00:00:00Z",
        },
    ]
    _install_table(root, "file_tracking", file_rows)

    agent_rows = [
        _agent_row(1, ALPHA_CORE, "AlphaCore", "CLASS", 1, 10),
        _agent_row(1, ALPHA_RUN, "run", "METHOD", 3, 5),
        _agent_row(1, DUP_ALPHA, "duplicate_name", "FUNCTION", 12, 14),
        _agent_row(2, DUP_BETA, "duplicate_name", "FUNCTION", 2, 4),
        _agent_row(2, HELPER, "helper", "FUNCTION", 6, 8),
        _agent_row(3, SPAN_ENTITY, "SpanFn", "FUNCTION", 10, 20),
        _agent_row(3, NULL_LINES, "NullLines", "FUNCTION", None, None),
        _agent_row(3, HALF_NULL, "HalfNull", "FUNCTION", 1, None),
        _agent_row(
            1, STUB_ALPHA, "AlphaCore", "EXTERNAL_SYMBOL", 1, 1,
            is_exported=False, fqn="alpha.core.AlphaCore",
        ),
        _agent_row(
            2, STUB_HELPR, "helperr", "EXTERNAL_SYMBOL", 9, 9,
            is_exported=False, fqn="beta.util.helperr",
        ),
        _agent_row(
            2, STUB_HELP, "help_stub", "EXTERNAL_SYMBOL", 9, 9,
            is_exported=False, fqn="beta.util.help_stub",
        ),
        _agent_row(
            4, STUB_WORKER, "worker_stub", "EXTERNAL_SYMBOL", 1, 1,
            is_exported=False, fqn="zeta.z.worker_stub",
        ),
        _agent_row(
            1, STUB_DUP, "dup_many", "EXTERNAL_SYMBOL", 1, 1,
            is_exported=False, fqn="alpha.core.dup_many",
        ),
    ]
    dup_specs = [
        (1, "dup_a", 10, 12),
        (1, "dup_b", 10, 11),
        (1, "dup_c", 30, 32),
        (2, "dup_e", 2, 3),
        (2, "dup_d", 5, 6),
        (3, "dup_f", 1, 2),
        (3, "dup_g", 4, 5),
        (4, "dup_h", 2, 3),
        (4, "dup_i", 3, 4),
        (4, "dup_j", 3, 3),
        (4, "dup_k", 9, 10),
    ]
    for file_id, suffix, start, end in dup_specs:
        entity_id = f"ent|{'alpha/core.py' if file_id == 1 else 'beta/util.py' if file_id == 2 else 'gamma/extra.py' if file_id == 3 else 'zeta/z.py'}::{suffix}"
        agent_rows.append(
            _agent_row(file_id, entity_id, "dup_many", "FUNCTION", start, end)
        )
    for index, entity_id in enumerate(WORKER_IDS):
        agent_rows.append(
            _agent_row(4, entity_id, f"worker_{index}", "FUNCTION", 20 + index, 20 + index)
        )
    _install_table(root, "agent_views", agent_rows)

    community_rows = [
        {
            "community_id": 1,
            "name": "alpha-leaf",
            "entity_count": 3,
            "file_count": 1,
            "top_entities": ["AlphaCore"],
            "description": None,
            "file_paths": ["alpha/core.py"],
            "member_entity_ids": [ALPHA_CORE],
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": "Heuristic Alpha",
            "parent_id": None,
            "level": 1,
            "llm_label": "LLM Alpha",
            "label_source": "agent",
            "label_input_hash": None,
            "label_model": "test",
        },
        {
            "community_id": 2,
            "name": "absorbed-leaf",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": [HELPER],
            "description": None,
            "file_paths": ["beta/util.py"],
            "member_entity_ids": [HELPER],
            "is_singleton": True,
            "absorbed_into": 1,
            "heuristic_label": "Absorbed Heuristic",
            "parent_id": None,
            "level": 1,
            "llm_label": "Absorbed Label",
            "label_source": "agent",
            "label_input_hash": None,
            "label_model": "test",
        },
        {
            "community_id": 3,
            "name": "plain-leaf",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": [SPAN_ENTITY],
            "description": None,
            "file_paths": ["gamma/extra.py"],
            "member_entity_ids": [SPAN_ENTITY],
            "is_singleton": True,
            "absorbed_into": None,
            "heuristic_label": "Heuristic Plain",
            "parent_id": None,
            "level": 1,
            "llm_label": None,
            "label_source": "heuristic",
            "label_input_hash": None,
            "label_model": None,
        },
        {
            "community_id": 4,
            "name": "name-only",
            "entity_count": 1,
            "file_count": 1,
            "top_entities": [NULL_LINES],
            "description": None,
            "file_paths": ["gamma/extra.py"],
            "member_entity_ids": [NULL_LINES],
            "is_singleton": True,
            "absorbed_into": None,
            "heuristic_label": None,
            "parent_id": None,
            "level": 1,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        },
    ]
    _install_table(root, "communities", community_rows)


@pytest.fixture(autouse=True)
def _quiet_logs():
    from batho.utils.logging import configure_logging

    configure_logging(quiet=True)


@pytest.fixture(scope="module")
def verify_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("batho_verify") / "repo"
    for directory in ("alpha", "beta", "gamma", "zeta"):
        (root / directory).mkdir(parents=True)
    (root / "alpha" / "core.py").write_text(
        "class AlphaCore:\n    def run(self):\n        return 1\n",
        encoding="utf-8",
    )
    (root / "beta" / "util.py").write_text(
        "def helper():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "gamma" / "extra.py").write_text(
        "def SpanFn():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "zeta" / "z.py").write_text(
        "def worker_0():\n    return 1\n",
        encoding="utf-8",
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
    limits: dict[str, Any] | None = None,
) -> FastMCP:
    cfg = tmp_path / f"repos-{repo_name}-{profile}.json"
    RepoRegistry(config_path=cfg).add(repo_name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits=limits or {},
        sessions_config={"enabled": False, "store_path": str(tmp_path / "sessions.db")},
    )


def _current_generation(repo: Path) -> int:
    meta_path = repo / ".batho" / "artifact" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return int(meta.get("generation", 0))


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


async def _call(
    app: FastMCP,
    *,
    repo: str = "sample",
    **kwargs: Any,
) -> dict[str, Any]:
    result = await app.call_tool(
        "batho_verify",
        {"repo": repo, **kwargs},
    )
    assert not result.is_error, result.content[0].text
    return result.structured_content


def test_tool_names_contract():
    assert verify_module.TOOL_NAMES == ("batho_verify",)


@pytest.mark.asyncio
async def test_verified_id_unresolved_id_and_name_resolution(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    payload = await _call(
        app,
        entities=[
            {"id": ALPHA_CORE},
            {"id": STUB_ALPHA},
            {"name": "SpanFn"},
            {"name": "AlphaCore"},
            {"id": "missing-id", "name": "AlphaCore"},
            {"name": "duplicate_name", "file": "alpha/core.py"},
            {"name": "duplicate_name", "file": "./beta/util.py"},
            {"name": "duplicate_name", "file": "beta\\util.py"},
        ],
    )
    results = payload["entity_results"]
    assert [result["input_index"] for result in results] == list(range(8))
    assert all(result["status"] == "verified" for result in results)
    assert all(result["nearest_matches"] == [] for result in results)

    core = results[0]
    assert core["canonical_entity_id"] == ALPHA_CORE
    assert core["entity_type"] == "CLASS"
    assert core["file"] == "alpha/core.py"
    assert core["start_line"] == 1
    assert core["end_line"] == 10

    stub = results[1]
    assert stub["canonical_entity_id"] == STUB_ALPHA
    assert stub["entity_type"] == "EXTERNAL_SYMBOL"
    assert stub["file"] == "alpha/core.py"
    assert stub["start_line"] == 1
    assert stub["end_line"] == 1

    span = results[2]
    assert span["canonical_entity_id"] == SPAN_ENTITY
    assert span["file"] == "gamma/extra.py"
    assert span["start_line"] == 10
    assert span["end_line"] == 20

    assert results[3]["canonical_entity_id"] == ALPHA_CORE
    assert results[4]["canonical_entity_id"] == ALPHA_CORE
    assert results[5]["canonical_entity_id"] == DUP_ALPHA
    assert results[6]["canonical_entity_id"] == DUP_BETA
    assert results[7]["canonical_entity_id"] == DUP_BETA


@pytest.mark.asyncio
async def test_ambiguous_matches_sorted_capped_and_real_only(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    payload = await _call(
        app,
        entities=[
            {"name": "dup_many"},
            {"name": "duplicate_name"},
        ],
    )
    many, pair = payload["entity_results"]
    assert many["status"] == "ambiguous"
    assert "canonical_entity_id" not in many
    assert "entity_type" not in many
    assert "file" not in many
    assert "start_line" not in many
    assert "end_line" not in many
    assert many["nearest_matches"] == [
        {
            "entity_id": expected,
            "name": "dup_many",
            "entity_type": "FUNCTION",
            "file": expected.split("|", 1)[1].split("::", 1)[0],
            "start_line": start,
            "end_line": end,
        }
        for expected, start, end in [
            (DUP_MANY_IDS[0], 10, 12),
            (DUP_MANY_IDS[1], 10, 11),
            (DUP_MANY_IDS[2], 30, 32),
            (DUP_MANY_IDS[4], 2, 3),
            (DUP_MANY_IDS[3], 5, 6),
            (DUP_MANY_IDS[5], 1, 2),
            (DUP_MANY_IDS[6], 4, 5),
            (DUP_MANY_IDS[7], 2, 3),
            (DUP_MANY_IDS[8], 3, 4),
            (DUP_MANY_IDS[9], 3, 3),
        ]
    ]
    assert len(many["nearest_matches"]) == 10
    assert all(
        not match["entity_id"].startswith("unresolved:")
        for match in many["nearest_matches"]
    )
    assert DUP_MANY_IDS[10] not in {
        match["entity_id"] for match in many["nearest_matches"]
    }
    assert STUB_DUP not in {
        match["entity_id"] for match in many["nearest_matches"]
    }

    assert pair["status"] == "ambiguous"
    assert [match["entity_id"] for match in pair["nearest_matches"]] == [
        DUP_ALPHA,
        DUP_BETA,
    ]
    assert [match["file"] for match in pair["nearest_matches"]] == [
        "alpha/core.py",
        "beta/util.py",
    ]


@pytest.mark.asyncio
async def test_not_found_nearest_matches_real_only_capped(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    payload = await _call(
        app,
        entities=[
            {"id": "missing-id"},
            {"name": "helpr"},
            {"name": "worker"},
            {"name": "zzzzzzzzzzzz"},
        ],
    )
    missing_id, typo, workers, nowhere = payload["entity_results"]

    assert missing_id["status"] == "not_found"
    assert missing_id["nearest_matches"] == []

    assert typo["status"] == "not_found"
    assert typo["nearest_matches"]
    assert len(typo["nearest_matches"]) <= 5
    assert typo["nearest_matches"][0]["entity_id"] == HELPER
    assert typo["nearest_matches"][0]["name"] == "helper"
    assert typo["nearest_matches"][0]["file"] == "beta/util.py"
    assert set(typo["nearest_matches"][0]) == {
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
    }
    assert all(
        not match["entity_id"].startswith("unresolved:")
        for match in typo["nearest_matches"]
    )
    assert all(
        match["entity_id"] != STUB_HELPR
        for match in typo["nearest_matches"]
    )

    assert workers["status"] == "not_found"
    assert len(workers["nearest_matches"]) == 5
    assert [match["entity_id"] for match in workers["nearest_matches"]] == WORKER_IDS[:5]
    assert all(
        not match["entity_id"].startswith("unresolved:")
        for match in workers["nearest_matches"]
    )
    assert STUB_WORKER not in {
        match["entity_id"] for match in workers["nearest_matches"]
    }

    assert nowhere["status"] == "not_found"
    assert nowhere["nearest_matches"] == []


@pytest.mark.asyncio
async def test_span_validation_boundaries_and_null_lines(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    entries = [
        {"id": SPAN_ENTITY},
        {"id": SPAN_ENTITY, "start_line": 10, "end_line": 20},
        {"id": SPAN_ENTITY, "start_line": 12, "end_line": 18},
        {"id": SPAN_ENTITY, "start_line": 11, "end_line": 11},
        {"id": SPAN_ENTITY, "start_line": 9, "end_line": 20},
        {"id": SPAN_ENTITY, "start_line": 10, "end_line": 21},
        {"id": SPAN_ENTITY, "start_line": 21, "end_line": 21},
        {"id": SPAN_ENTITY, "start_line": 15, "end_line": 12},
        {"id": SPAN_ENTITY, "start_line": 12},
        {"id": SPAN_ENTITY, "end_line": 18},
        {"id": NULL_LINES, "start_line": 1, "end_line": 1},
        {"id": NULL_LINES},
        {"id": HALF_NULL, "start_line": 1, "end_line": 1},
        {"id": HALF_NULL},
    ]
    payload = await _call(app, entities=entries)
    results = payload["entity_results"]
    expected_statuses = [
        "verified",
        "verified",
        "verified",
        "verified",
        "invalid_span",
        "invalid_span",
        "invalid_span",
        "invalid_span",
        "invalid_span",
        "invalid_span",
        "invalid_span",
        "verified",
        "invalid_span",
        "verified",
    ]
    assert [result["status"] for result in results] == expected_statuses
    for result in results:
        assert result["nearest_matches"] == []
        assert result["input_index"] == results.index(result)
        if result["status"] in {"verified", "invalid_span"}:
            assert "canonical_entity_id" in result
            assert "entity_type" in result
            assert "file" in result
            assert "start_line" in result
            assert "end_line" in result
    invalid = results[4]
    assert invalid["canonical_entity_id"] == SPAN_ENTITY
    assert invalid["file"] == "gamma/extra.py"
    assert invalid["start_line"] == 10
    assert invalid["end_line"] == 20
    null_result = results[10]
    assert null_result["status"] == "invalid_span"
    assert null_result["canonical_entity_id"] == NULL_LINES
    assert null_result["start_line"] is None
    assert null_result["end_line"] is None
    assert results[12]["canonical_entity_id"] == HALF_NULL
    assert results[12]["end_line"] is None


@pytest.mark.asyncio
async def test_generation_mismatch_marks_all_results_stale(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    current = _current_generation(verify_repo)
    stale = await _call(
        app,
        artifact_generation=current + 1,
        entities=[
            {"id": ALPHA_CORE},
            {"name": "no_such_name"},
            {"id": SPAN_ENTITY, "start_line": 10, "end_line": 20},
        ],
        community_ids=[1, 2, 999],
    )
    assert stale["artifact_generation"] == current
    assert stale["meta"] == {
        "repo": "sample",
        "resolved_via": "explicit",
        "artifact_generation": current,
    }
    assert [result["input_index"] for result in stale["entity_results"]] == [0, 1, 2]
    assert all(
        result["status"] == "stale_generation"
        for result in stale["entity_results"]
    )
    assert all(
        result["nearest_matches"] == []
        for result in stale["entity_results"]
    )
    assert all(
        "canonical_entity_id" not in result
        for result in stale["entity_results"]
    )
    assert [result["input_index"] for result in stale["community_results"]] == [
        0,
        1,
        2,
    ]
    assert [result["community_id"] for result in stale["community_results"]] == [
        1,
        2,
        999,
    ]
    assert all(
        result["status"] == "stale_generation"
        for result in stale["community_results"]
    )
    assert len(stale["errors"]) == 1
    assert "STALE_GENERATION" in stale["errors"][0]
    assert str(current) in stale["errors"][0]
    assert str(current + 1) in stale["errors"][0]

    empty_stale = await _call(app, artifact_generation=current + 1)
    assert empty_stale["entity_results"] == []
    assert empty_stale["community_results"] == []
    assert empty_stale["errors"]
    assert empty_stale["artifact_generation"] == current

    matched = await _call(
        app,
        artifact_generation=current,
        entities=[{"id": ALPHA_CORE}],
    )
    assert matched["errors"] == []
    assert matched["entity_results"][0]["status"] == "verified"


@pytest.mark.asyncio
async def test_community_results_verified_missing_absorbed(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    payload = await _call(app, community_ids=[1, 2, 3, 4, 999, 2])
    results = payload["community_results"]
    assert [result["input_index"] for result in results] == [0, 1, 2, 3, 4, 5]
    assert [result["community_id"] for result in results] == [1, 2, 3, 4, 999, 2]
    assert [result["status"] for result in results] == [
        "verified",
        "verified",
        "verified",
        "verified",
        "not_found",
        "verified",
    ]
    assert results[0]["label"] == "LLM Alpha"
    assert results[0].get("absorbed_into") is None
    assert results[1]["label"] == "Absorbed Label"
    assert results[1]["absorbed_into"] == 1
    assert results[2]["label"] == "Heuristic Plain"
    assert results[2].get("absorbed_into") is None
    assert results[3]["label"] == "name-only"
    assert results[3].get("absorbed_into") is None
    assert results[4] == {
        "input_index": 4,
        "community_id": 999,
        "status": "not_found",
    }
    assert results[5]["label"] == "Absorbed Label"
    assert results[5]["absorbed_into"] == 1


@pytest.mark.asyncio
async def test_caps_malformed_entries_and_empty_batches(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)

    too_many_entities = await app.call_tool(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [{"id": ALPHA_CORE}] * 501,
        },
    )
    assert too_many_entities.is_error
    assert too_many_entities.structured_content["error_type"] == "client_error"
    assert "500" in too_many_entities.structured_content["message"]

    too_many_communities = await app.call_tool(
        "batho_verify",
        {
            "repo": "sample",
            "community_ids": [1] * 501,
        },
    )
    assert too_many_communities.is_error
    assert (
        too_many_communities.structured_content["error_type"] == "client_error"
    )
    assert "community_ids" in too_many_communities.structured_content["message"]

    wide_app = _make_app(
        tmp_path,
        verify_repo,
        repo_name="sample-wide",
        limits={"max_filter_list": 500},
    )
    wide_too_many = await wide_app.call_tool(
        "batho_verify",
        {
            "repo": "sample-wide",
            "community_ids": [1] * 501,
        },
    )
    assert wide_too_many.is_error
    assert wide_too_many.structured_content["error_type"] == "client_error"
    assert "500" in wide_too_many.structured_content["message"]
    max_entities = await _call(
        wide_app,
        repo="sample-wide",
        entities=[{"id": ALPHA_CORE}] * 500,
        community_ids=[1] * 500,
    )
    assert len(max_entities["entity_results"]) == 500
    assert len(max_entities["community_results"]) == 500
    assert all(
        result["status"] == "verified" for result in max_entities["entity_results"]
    )
    assert all(
        result["status"] == "verified" for result in max_entities["community_results"]
    )

    bad_entity_cases = [
        ([{"file": "alpha/core.py"}], "entities[0]"),
        ([{"id": ALPHA_CORE}, {"name": "x", "start_line": "1"}], "entities[1].start_line"),
        ([{"id": 123}], "entities[0].id"),
        ([{"name": 99}], "entities[0].name"),
        ([{"id": ""}], "entities[0].id"),
        ([{"id": ALPHA_CORE, "file": 7}], "entities[0].file"),
        ([{"id": ALPHA_CORE, "end_line": True}], "entities[0].end_line"),
        (["not-an-object"], "entities[0]"),
        (
            [{"id": ALPHA_CORE}, {"id": ALPHA_RUN, "start_line": 1.5}],
            "entities[1].start_line",
        ),
    ]
    for entries, fragment in bad_entity_cases:
        result = await app.call_tool(
            "batho_verify",
            {"repo": "sample", "entities": entries},
        )
        assert result.is_error, fragment
        assert result.structured_content["error_type"] == "client_error"
        assert fragment in result.structured_content["message"]

    bad_community_cases = [
        (["mode"], "community_ids[0]"),
        ([1.5], "community_ids[0]"),
        ([True], "community_ids[0]"),
        ([1, None], "community_ids[1]"),
    ]
    for ids, fragment in bad_community_cases:
        result = await app.call_tool(
            "batho_verify",
            {"repo": "sample", "community_ids": ids},
        )
        assert result.is_error, fragment
        assert result.structured_content["error_type"] == "client_error"
        assert fragment in result.structured_content["message"]

    empty = await _call(app)
    assert empty["entity_results"] == []
    assert empty["community_results"] == []
    assert empty["errors"] == []
    assert empty["artifact_generation"] == _current_generation(verify_repo)
    assert empty["meta"]["repo"] == "sample"
    assert empty["meta"]["resolved_via"] == "explicit"


@pytest.mark.asyncio
async def test_batch_order_and_determinism(tmp_path: Path, verify_repo: Path):
    app = _make_app(tmp_path, verify_repo)
    kwargs = {
        "entities": [
            {"id": ALPHA_CORE},
            {"id": "missing"},
            {"id": SPAN_ENTITY, "start_line": 12, "end_line": 18},
            {"name": "dup_many"},
            {"name": "helpr"},
            {"name": "SpanFn"},
            {"id": SPAN_ENTITY, "start_line": 1, "end_line": 1},
        ],
        "community_ids": [999, 1, 2],
    }
    first = await _call(app, **kwargs)
    second = await _call(app, **kwargs)
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert [result["input_index"] for result in first["entity_results"]] == list(
        range(7)
    )
    assert [result["status"] for result in first["entity_results"]] == [
        "verified",
        "not_found",
        "verified",
        "ambiguous",
        "not_found",
        "verified",
        "invalid_span",
    ]
    assert [result["input_index"] for result in first["community_results"]] == [
        0,
        1,
        2,
    ]
    assert [result["community_id"] for result in first["community_results"]] == [
        999,
        1,
        2,
    ]


@pytest.mark.asyncio
async def test_schema_title_meta_and_annotations(
    tmp_path: Path, verify_repo: Path
):
    app = _make_app(tmp_path, verify_repo)
    tools = await app.list_tools()
    tool = next(tool for tool in tools if tool.name == "batho_verify")
    assert tool.title and tool.title.strip()
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    validator = Draft202012Validator(tool.output_schema)

    success_payload = await _call(
        app,
        entities=[
            {"id": ALPHA_CORE},
            {"name": "dup_many"},
            {"id": "missing"},
            {"id": SPAN_ENTITY, "start_line": 1, "end_line": 1},
        ],
        community_ids=[1, 2, 999],
    )
    validator.validate(success_payload)

    stale_payload = await _call(
        app,
        artifact_generation=_current_generation(verify_repo) + 1,
        entities=[{"id": ALPHA_CORE}],
        community_ids=[1],
    )
    validator.validate(stale_payload)

    empty_payload = await _call(app)
    validator.validate(empty_payload)

    error_result = await app.call_tool(
        "batho_verify",
        {"repo": "sample", "entities": [{"id": "x", "start_line": "bad"}]},
    )
    validator.validate(error_result.structured_content)


@pytest.mark.asyncio
async def test_read_only_no_writes(tmp_path: Path, verify_repo: Path):
    app = _make_app(tmp_path, verify_repo)
    before = _snapshot(verify_repo)
    await _call(
        app,
        entities=[
            {"id": ALPHA_CORE},
            {"name": "dup_many"},
            {"name": "helpr"},
            {"id": SPAN_ENTITY, "start_line": 12, "end_line": 18},
        ],
        community_ids=[1, 2, 999],
    )
    await _call(
        app,
        artifact_generation=_current_generation(verify_repo) + 1,
        entities=[{"id": ALPHA_CORE}],
        community_ids=[1],
    )
    after = _snapshot(verify_repo)
    assert before == after


def test_profile_registration_and_gating(tmp_path: Path, verify_repo: Path):
    for profile in ("harness", "harness-apply", "all"):
        assert "batho_verify" in PROFILE_TOOLS[profile]
        app = _make_app(tmp_path, verify_repo, repo_name=f"p-{profile}", profile=profile)
        names = {tool.name for tool in asyncio.run(app.list_tools())}
        assert "batho_verify" in names

    default_app = _make_app(tmp_path, verify_repo, repo_name="p-default", profile="default")
    default_names = {tool.name for tool in asyncio.run(default_app.list_tools())}
    assert "batho_verify" not in default_names

    gated = FastMCP("gated-empty")
    gated_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=gated,
    )
    verify_module.register(gated, gated_ctx)
    assert asyncio.run(gated.list_tools()) == []

    allowed_app = FastMCP("gated-allowed")
    allowed_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset({"batho_verify"}),
        app=allowed_app,
    )
    verify_module.register(allowed_app, allowed_ctx)
    allowed_names = {tool.name for tool in asyncio.run(allowed_app.list_tools())}
    assert allowed_names == {"batho_verify"}
