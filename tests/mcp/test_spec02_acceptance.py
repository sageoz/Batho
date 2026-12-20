"""Spec 02 final integration and acceptance checks (task-72, MTES-1…MTES-10).

MTES coverage map:
- MTES-1: legacy compatibility baseline/allowlist/goldens and default 29/25.
- MTES-2: merged tools reuse Spec 1 metadata/graph/status helpers (static + runtime).
- MTES-3: merged registration matrix + all-42 descriptor/schema/title/annotation
  contracts + representative merged-tool invocations validating outputSchema.
- MTES-4: batho_verify status matrix (verified/not_found/invalid_span/
  stale_generation, batch order, community results, real-only nearest matches).
- MTES-5: engine helper availability and zero-write parity (ME-1…ME-5).
- MTES-6: profile counts, sessions-disabled matrix, capabilities effective tools,
  and deterministic ``--list-tools --json`` across profiles.
- MTES-7: refine_plan control fields, ME-4 candidate parity, gaps parity with
  refine_report, and refine_validate literal no-write flags.
- MTES-8: gate artifacts/decision record alignment with approved/implemented set.
- MTES-9: security/error hygiene (clean envelopes, no tracebacks, caps,
  confinement, read-only snapshot).
- MTES-10: regression-suite inventory and default-profile surface integrity.

Per-tool suites remain the detailed contract coverage; this module is the
cross-tool integration gate.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.profiles import (
    ALL_TOOL_NAMES,
    LEGACY_TOOL_NAMES,
    MERGED_TOOL_NAMES,
    PROFILE_TOOLS,
    READ_ONLY_TOOL_NAMES,
    SESSION_TOOL_NAMES,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_MCP = REPO_ROOT / "tests" / "mcp"
GOLDEN_DIR = TESTS_MCP / "golden"
DOCS_LOCAL = REPO_ROOT / "docs-local"
ANALYSIS_REPORT = DOCS_LOCAL / "batho-mcp" / "session-analysis-2026-12-19.md"

_LEGACY_SET = frozenset(LEGACY_TOOL_NAMES)
_SESSION_SET = frozenset(SESSION_TOOL_NAMES)
_MERGED_SET = frozenset(MERGED_TOOL_NAMES)
_DEFAULT_SET = frozenset(PROFILE_TOOLS["default"])
_DEFAULT_DISABLED = frozenset(
    {"batho_build", "batho_export", "batho_gc", "batho_load"}
)
_DEFAULT_EXPOSED_SET = _DEFAULT_SET - _DEFAULT_DISABLED
_HARNESS_SET = frozenset(PROFILE_TOOLS["harness"])
_HARNESS_APPLY_SET = frozenset(PROFILE_TOOLS["harness-apply"])
_ALL_SET = frozenset(PROFILE_TOOLS["all"])

_VALID_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: acceptance_valid
name: Acceptance Valid
version: 1.0.0
enabled: true
rules: []
"""

_ENGINE_HELPER_TEST_FILES = (
    "tests/plugins/test_validate_inline.py",
    "tests/enrich/test_fixture_gate_inline.py",
    "tests/modules/graph/test_decisions_validate_only.py",
    "tests/refine/test_candidate_state.py",
    "tests/agent_layer/test_residuals_reader.py",
)


def _patch_config(monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any]) -> None:
    import batho.core.config as config_mod

    monkeypatch.setattr(config_mod, "get_config_with_root", lambda *a, **k: cfg)


def _names(app: Any) -> list[str]:
    return sorted(tool.name for tool in asyncio.run(app.list_tools()))


def _cli_args(tmp_path: Path, **overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "root": str(tmp_path),
        "no_watch": True,
        "enable_tool": [],
        "profile": None,
        "list_tools": False,
        "json": False,
        "session_store": None,
        "no_session_auto_resume": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    out: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        stat = path.stat()
        if path.is_dir():
            out[rel] = (-1, stat.st_mode, "dir")
        elif path.is_file():
            out[rel] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return out


def _app_for_repo(
    tmp_path: Path,
    repo: Path,
    *,
    profile: str = "all",
    sessions_enabled: bool = False,
) -> Any:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": sessions_enabled},
    )


def _load_compat_module() -> Any:
    path = TESTS_MCP / "test_tool_definition_compat.py"
    spec = importlib.util.spec_from_file_location("_spec02_compat_ref", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("_spec02_compat_ref", module)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# MTES-1: legacy compatibility unchanged at default profile
# ---------------------------------------------------------------------------


def test_mtes1_legacy_compat_baseline_allowlist_and_goldens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config(monkeypatch, {})
    allowlist = json.loads(
        (GOLDEN_DIR / "allowlist_spec01.json").read_text(encoding="utf-8")
    )
    assert allowlist["schema"] == "batho.mcp-spec01-allowlist.v1"
    assert allowlist["done"] is True
    assert allowlist["new_tools"] == list(SESSION_TOOL_NAMES)

    baseline = json.loads(
        (GOLDEN_DIR / "tool_definitions_baseline_27.json").read_text(
            encoding="utf-8"
        )
    )
    baseline_names = {tool["name"] for tool in baseline["tools"]}
    assert len(baseline_names) == 27
    assert baseline_names == set(LEGACY_TOOL_NAMES)

    compat = _load_compat_module()

    default_full = create_app(
        root=str(tmp_path), profile="default", disabled_tools=set()
    )
    full_names = _names(default_full)
    assert len(full_names) == 29
    assert full_names == sorted(_DEFAULT_SET)
    assert not (set(full_names) & set(MERGED_TOOL_NAMES))
    assert set(full_names) == baseline_names | set(SESSION_TOOL_NAMES)

    current = compat.snapshot_descriptors(default_full)
    assert compat.diff_descriptors(baseline, current, allowlist) == []

    default_secure = create_app(root=str(tmp_path), profile="default")
    secure_names = _names(default_secure)
    assert len(secure_names) == 25
    assert secure_names == sorted(_DEFAULT_EXPOSED_SET)
    assert not (set(secure_names) & _DEFAULT_DISABLED)
    assert not (set(secure_names) & set(MERGED_TOOL_NAMES))

    assert len(compat.GOLDEN_TOOL_NAMES) == 13
    for tool_name in compat.GOLDEN_TOOL_NAMES:
        golden_path = GOLDEN_DIR / "legacy_outputs" / f"{tool_name}.json"
        assert golden_path.is_file(), golden_path
        payload = json.loads(golden_path.read_text(encoding="utf-8"))
        assert payload["schema"] == "batho.mcp-legacy-output.v1"
        assert isinstance(payload["args"], dict)
        assert isinstance(payload["structured_content"], dict)


# ---------------------------------------------------------------------------
# MTES-2: Spec 1 helper reuse (static + runtime parity)
# ---------------------------------------------------------------------------


def test_mtes2_spec01_helper_parity_static_and_runtime() -> None:
    from batho.mcp import graph_builder, metadata, status

    raw_meta = json.dumps({"bsg.category": "source", "bsg.language": "python"})
    parsed = metadata.parse_metadata(raw_meta)
    assert parsed == {"bsg.category": "source", "bsg.language": "python"}
    normalized = metadata.validate_metadata_filters(
        [{"key": "bsg.category", "op": "eq", "value": "source"}]
    )
    assert normalized == [
        {"key": "bsg.category", "op": "eq", "value": "source"}
    ]
    assert metadata.metadata_matches(parsed, normalized) is True
    assert (
        metadata.metadata_matches(
            parsed, [{"key": "bsg.category", "op": "neq", "value": "source"}]
        )
        is False
    )
    projected, truncated = metadata.project_metadata(
        raw_meta, include_metadata=True, metadata_keys=["bsg.category"]
    )
    assert projected == {"bsg.category": "source"}
    assert truncated == []
    projection = metadata.parse_fields(["name", "file", "metadata.bsg.category"])
    node = metadata.project_node(
        {
            "id": "e1",
            "type": "FUNCTION",
            "name": "helper",
            "file": "utils.py",
            "metadata": {"bsg.category": "source", "bsg.language": "python"},
        },
        projection,
    )
    assert node == {
        "name": "helper",
        "file": "utils.py",
        "metadata": {"bsg.category": "source"},
    }

    storage_row = {
        "raw_content": "def helper(obj):\n    return obj",
        "parent_id": None,
        "start_byte": 0,
        "end_byte": 28,
    }
    source = graph_builder.build_source_dict(storage_row, max_source_chars=5)
    assert source["raw_content"] == "def h"
    assert source["original_chars"] == len(storage_row["raw_content"])
    assert source["truncated"] is True
    agent_row = {
        "entity_id": "e1",
        "entity_type": "FUNCTION",
        "name": "helper",
        "start_line": 1,
        "end_line": 2,
        "signature": "def helper(obj):",
        "is_exported": False,
        "fqn": None,
        "metadata_json": raw_meta,
    }
    built_node = graph_builder.build_node_dict(
        agent_row,
        storage_row,
        include_metadata=True,
        metadata_keys=["bsg.category"],
        include_source=True,
        max_source_chars=5,
    )
    assert built_node["id"] == "e1"
    assert built_node["metadata"] == {"bsg.category": "source"}
    assert built_node["source"]["truncated"] is True
    assert built_node["source"]["raw_content"] == "def h"

    merged_dir = REPO_ROOT / "batho" / "mcp" / "merged"
    helper_modules = {
        "batho.mcp.metadata": {
            "parse_metadata",
            "validate_metadata_filters",
            "validate_metadata_keys",
            "metadata_matches",
            "parse_fields",
            "project_node",
            "effective_metadata_options",
        },
        "batho.mcp.graph_builder": {
            "build_node_dict",
            "build_source_dict",
            "build_dual_output",
            "build_edge_dict",
            "normalize_legacy_rel_rows",
            "select_storage_row",
            "truncate_to_budget",
            "estimate_tokens",
            "format_file_connectivity",
        },
        "batho.mcp.status": {
            "read_table_or_none",
            "table_rows",
            "artifact_identity",
            "active_tables",
            "reconcile_counts",
            "metadata_coverage",
            "refinement_status",
        },
    }
    imported: dict[str, set[str]] = {name: set() for name in helper_modules}
    merged_top_level_defs: set[str] = set()
    for path in sorted(merged_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in helper_modules:
                for alias in node.names:
                    imported[node.module].add(alias.name)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                merged_top_level_defs.add(node.name)
    for module_name, required in helper_modules.items():
        missing = required - imported[module_name]
        assert not missing, f"{module_name} helpers not reused: {sorted(missing)}"

    canonical_public = {
        name
        for module in (metadata, graph_builder, status)
        for name, value in vars(module).items()
        if not name.startswith("_")
        and callable(value)
        and getattr(value, "__module__", "") == module.__name__
    }
    duplicated = merged_top_level_defs & canonical_public
    assert not duplicated, f"merged modules duplicate helpers: {sorted(duplicated)}"


# ---------------------------------------------------------------------------
# MTES-3: registration matrix + all-42 descriptors + representative outputs
# ---------------------------------------------------------------------------


def test_mtes3_profile_registration_and_all_42_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.mcp.tools import TOOLSETS

    _patch_config(monkeypatch, {})
    known_toolsets = set(TOOLSETS)
    assert len(known_toolsets) == 6

    default_names = _names(
        create_app(root=str(tmp_path), profile="default", disabled_tools=set())
    )
    assert len(default_names) == 29
    assert default_names == sorted(_DEFAULT_SET)
    assert not (set(default_names) & _MERGED_SET)

    harness_names = _names(
        create_app(root=str(tmp_path), profile="harness", disabled_tools=set())
    )
    assert len(harness_names) == 18
    assert harness_names == sorted(_HARNESS_SET)
    assert _MERGED_SET <= set(harness_names)

    harness_apply_names = _names(
        create_app(
            root=str(tmp_path), profile="harness-apply", disabled_tools=set()
        )
    )
    assert len(harness_apply_names) == 20
    assert harness_apply_names == sorted(_HARNESS_APPLY_SET)
    assert _MERGED_SET <= set(harness_apply_names)

    all_app = create_app(
        root=str(tmp_path), profile="all", disabled_tools=set()
    )
    all_names = _names(all_app)
    assert len(all_names) == 42
    assert all_names == sorted(_ALL_SET)
    assert set(all_names) == set(ALL_TOOL_NAMES)

    tools = {tool.name: tool for tool in asyncio.run(all_app.list_tools())}
    for name in ALL_TOOL_NAMES:
        tool = tools[name]
        assert isinstance(tool.title, str) and tool.title.strip(), name
        schema = tool.output_schema
        assert schema, f"{name} missing outputSchema"
        assert schema.get("type") == "object", name
        assert schema.get("x-batho-schema-version") == 1, name
        Draft202012Validator.check_schema(schema)
        branches = schema.get("anyOf")
        assert isinstance(branches, list) and len(branches) >= 2, name
        annotations = tool.annotations
        assert annotations is not None, name
        assert isinstance(annotations.readOnlyHint, bool), name
        assert isinstance(annotations.destructiveHint, bool), name
        meta = tool.meta or {}
        assert meta.get("batho.output_schema") is True, name
        assert meta.get("batho.read_only") is annotations.readOnlyHint, name
        assert meta.get("batho.toolset") in known_toolsets, (
            name,
            meta.get("batho.toolset"),
        )

    for name in MERGED_TOOL_NAMES:
        tool = tools[name]
        assert tool.annotations.readOnlyHint is True, name
        assert tool.annotations.destructiveHint is False, name
        assert tool.annotations.idempotentHint is True, name
        assert tool.annotations.openWorldHint is False, name
        assert tool.meta["batho.read_only"] is True, name
        assert name in READ_ONLY_TOOL_NAMES
        assert (TESTS_MCP / f"test_{name}.py").is_file(), name


@pytest.mark.asyncio
async def test_mtes3_mtes7_mtes9_merged_tools_on_built_artifact(
    built_artifact: Path, tmp_path: Path
) -> None:
    from batho.orchestrator.refine_loop import candidate_state

    app = _app_for_repo(tmp_path, built_artifact, profile="all")
    tools = {tool.name: tool for tool in await app.list_tools()}
    assert len(tools) == 40
    assert _MERGED_SET <= set(tools)
    merged_tools = [name for name in MERGED_TOOL_NAMES if name in tools]
    assert merged_tools == list(MERGED_TOOL_NAMES)

    async def valid_call(name: str, arguments: dict[str, Any]) -> Any:
        result = await app.call_tool(name, arguments)
        assert not result.is_error, (
            f"{name}: "
            f"{result.content[0].text if result.content else result}"
        )
        schema = tools[name].output_schema
        Draft202012Validator(schema).validate(result.structured_content)
        return result

    async def error_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await app.call_tool(name, arguments)
        assert result.is_error, f"{name} unexpectedly succeeded"
        view = result.structured_content
        assert isinstance(view, dict)
        assert view.get("error") is True
        assert view.get("error_type") in {
            "client_error",
            "external_error",
            "server_error",
        }
        assert isinstance(view.get("message"), str) and view["message"]
        assert isinstance(view.get("retryable"), bool)
        text = result.content[0].text if result.content else ""
        assert "Traceback" not in text
        assert "Traceback" not in json.dumps(view, default=str)
        Draft202012Validator(tools[name].output_schema).validate(view)
        return view

    before = _snapshot_tree(built_artifact)
    payloads: dict[str, dict[str, Any]] = {}

    query_res = await valid_call(
        "batho_query",
        {
            "repo": "sample",
            "query": "helper",
            "file_path": "utils.py",
            "limit": 5,
        },
    )
    payloads["batho_query"] = query_res.structured_content
    query_nodes = query_res.structured_content["graph"]["nodes"]
    assert query_nodes
    node = next(n for n in query_nodes if n.get("type") == "FUNCTION")
    entity_id = node["id"]
    span_start = node["start_line"]
    span_end = node["end_line"]
    assert isinstance(span_start, int) and isinstance(span_end, int)
    assert span_start <= span_end

    overview_res = await valid_call("batho_overview", {"repo": "sample"})
    payloads["batho_overview"] = overview_res.structured_content

    payloads["batho_entity"] = (
        await valid_call(
            "batho_entity", {"repo": "sample", "entity_id": entity_id}
        )
    ).structured_content
    payloads["batho_file"] = (
        await valid_call(
            "batho_file", {"repo": "sample", "file_path": "utils.py"}
        )
    ).structured_content
    payloads["batho_impact"] = (
        await valid_call(
            "batho_impact",
            {
                "repo": "sample",
                "scope": {"kind": "entity", "value": entity_id},
            },
        )
    ).structured_content
    payloads["batho_context"] = (
        await valid_call(
            "batho_context",
            {
                "repo": "sample",
                "scope": {"kind": "entity", "value": entity_id},
            },
        )
    ).structured_content
    payloads["batho_metadata"] = (
        await valid_call("batho_metadata", {"repo": "sample"})
    ).structured_content
    payloads["batho_changes"] = (
        await valid_call("batho_changes", {"repo": "sample"})
    ).structured_content
    communities_res = await valid_call(
        "batho_communities", {"repo": "sample"}
    )
    payloads["batho_communities"] = communities_res.structured_content
    communities = communities_res.structured_content["communities"]
    assert communities
    community_id = communities[0]["community_id"]

    plan_res = await valid_call("batho_refine_plan", {"repo": "sample"})
    plan = plan_res.structured_content
    payloads["batho_refine_plan"] = plan
    required_control = {
        "artifact_generation",
        "journal_head",
        "plugin_hash",
        "bundle_hash",
        "candidate_detection",
        "journal_available",
        "budget",
        "stall",
        "journal",
        "residual",
        "residual_status",
        "artifact_sections_available",
        "scope_applied",
        "sections",
        "meta",
    }
    assert required_control <= set(plan)
    assert plan["candidate_detection"] == candidate_state(
        built_artifact.resolve()
    )
    assert plan["residual_status"] == {
        "present": False,
        "schema": None,
        "warnings": [],
    }
    assert plan["journal_available"] is False
    assert {"spent_min", "budget_min", "usable_min", "remaining_min"} <= set(
        plan["budget"]
    )
    assert {"stall_streak", "stall_threshold"} <= set(plan["stall"])

    gaps_plan_res = await valid_call(
        "batho_refine_plan",
        {
            "repo": "sample",
            "section": "gaps",
            "include_samples": True,
            "sample_limit": 3,
        },
    )
    gaps_report_res = await valid_call(
        "refine_report", {"repo": "sample", "section": "gaps"}
    )
    plan_gaps = gaps_plan_res.structured_content["sections"]["gaps"]
    report_gaps = gaps_report_res.structured_content["sections"]["gaps"]
    assert "samples_by_gap" in plan_gaps
    assert {
        key: value
        for key, value in plan_gaps.items()
        if key != "samples_by_gap"
    } == report_gaps
    gap_names = {gap["gap"] for gap in plan_gaps["gaps"]}
    samples = plan_gaps["samples_by_gap"]
    assert set(samples) <= gap_names
    sample_ids: list[str] = []
    for ids in samples.values():
        assert ids == sorted(set(ids))
        assert len(ids) <= 3
        sample_ids.extend(ids)
    if sample_ids:
        sample_verify = await valid_call(
            "batho_verify",
            {
                "repo": "sample",
                "entities": [
                    {"id": sample_id}
                    for sample_id in sorted(set(sample_ids))
                ],
            },
        )
        assert all(
            result["status"] == "verified"
            for result in sample_verify.structured_content["entity_results"]
        )

    verify_res = await valid_call(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [{"id": entity_id}],
            "community_ids": [community_id],
        },
    )
    payloads["batho_verify"] = verify_res.structured_content
    capabilities_res = await valid_call(
        "batho_capabilities", {"repo": "sample"}
    )
    payloads["batho_capabilities"] = capabilities_res.structured_content
    assert capabilities_res.structured_content["server"]["tool_count"] == 40
    assert _MERGED_SET <= set(
        capabilities_res.structured_content["server"]["tool_names"]
    )
    payloads["batho_refine_validate"] = (
        await valid_call(
            "batho_refine_validate",
            {
                "repo": "sample",
                "files": [
                    {
                        "path": "inline.yaml",
                        "kind": "plugin",
                        "content": _VALID_PLUGIN,
                    }
                ],
                "validate_fixtures": False,
            },
        )
    ).structured_content
    validate_payload = payloads["batho_refine_validate"]
    assert validate_payload["valid"] is True
    assert validate_payload["journal_written"] is False
    assert validate_payload["published"] is False
    assert len(validate_payload["file_results"]) == 1

    assert set(payloads) == set(MERGED_TOOL_NAMES)
    for name, payload in payloads.items():
        meta = payload.get("meta")
        assert isinstance(meta, dict), name
        assert meta.get("repo") == "sample", name
        assert meta.get("resolved_via") == "explicit", name
        assert "artifact_generation" in meta, name

    second_overview = await valid_call(
        "batho_overview", {"repo": "sample"}
    )
    assert (
        second_overview.structured_content
        == overview_res.structured_content
    )
    assert second_overview.content[0].text == overview_res.content[0].text

    traversal_err = await error_call(
        "batho_file", {"repo": "sample", "file_path": "../../etc/passwd"}
    )
    assert traversal_err["error_type"] == "client_error"
    filter_err = await error_call(
        "batho_query",
        {
            "repo": "sample",
            "metadata_filters": [
                {"key": "bsg.category", "op": "bogus", "value": "source"}
            ],
        },
    )
    assert "allowed ops" in filter_err["message"] or "unknown op" in filter_err[
        "message"
    ]
    validate_err = await error_call(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                {
                    "path": "../escape.yaml",
                    "kind": "plugin",
                    "content": _VALID_PLUGIN,
                }
            ],
        },
    )
    assert validate_err["error_type"] == "client_error"
    verify_err = await error_call(
        "batho_verify",
        {"repo": "sample", "entities": [{"file": "utils.py"}]},
    )
    assert verify_err["error_type"] == "client_error"
    cap_err = await error_call(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [{"id": entity_id}] * 501,
        },
    )
    assert "500" in cap_err["message"]

    assert _snapshot_tree(built_artifact) == before


# ---------------------------------------------------------------------------
# MTES-4: batho_verify status matrix on a real artifact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mtes4_batho_verify_status_matrix(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app_for_repo(tmp_path, built_artifact, profile="all")
    tools = {tool.name: tool for tool in await app.list_tools()}

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await app.call_tool(name, arguments)
        assert not result.is_error, (
            f"{name}: "
            f"{result.content[0].text if result.content else result}"
        )
        Draft202012Validator(tools[name].output_schema).validate(
            result.structured_content
        )
        return result.structured_content

    query = await call(
        "batho_query",
        {
            "repo": "sample",
            "query": "helper",
            "file_path": "utils.py",
            "limit": 5,
        },
    )
    node = next(
        n for n in query["graph"]["nodes"] if n.get("type") == "FUNCTION"
    )
    entity_id = node["id"]
    start = node["start_line"]
    end = node["end_line"]
    assert isinstance(start, int) and isinstance(end, int)
    assert start <= end

    communities = await call("batho_communities", {"repo": "sample"})
    community_id = communities["communities"][0]["community_id"]

    payload = await call(
        "batho_verify",
        {
            "repo": "sample",
            "entities": [
                {"id": entity_id},
                {"id": entity_id, "start_line": start, "end_line": end},
                {"id": entity_id, "start_line": start, "end_line": start},
                {
                    "id": entity_id,
                    "start_line": end + 1,
                    "end_line": end + 1,
                },
                {
                    "id": entity_id,
                    "start_line": end + 1,
                    "end_line": start,
                },
                {"id": "missing-id-spec02-acceptance"},
                {"name": "helpr"},
            ],
            "community_ids": [community_id, 999999, community_id],
        },
    )
    results = payload["entity_results"]
    assert [result["input_index"] for result in results] == list(range(7))
    assert [result["status"] for result in results] == [
        "verified",
        "verified",
        "verified",
        "invalid_span",
        "invalid_span",
        "not_found",
        "not_found",
    ]
    for result in results[:5]:
        assert result["canonical_entity_id"] == entity_id
        assert result["entity_type"] == "FUNCTION"
        assert result["file"] == "utils.py"
        assert result["start_line"] == start
        assert result["end_line"] == end
        assert result["nearest_matches"] == []
    assert results[5]["nearest_matches"] == []
    assert 1 <= len(results[6]["nearest_matches"]) <= 5
    assert all(
        not match["entity_id"].startswith("unresolved:")
        for match in results[6]["nearest_matches"]
    )

    community_results = payload["community_results"]
    assert [result["input_index"] for result in community_results] == [0, 1, 2]
    assert [result["community_id"] for result in community_results] == [
        community_id,
        999999,
        community_id,
    ]
    assert [result["status"] for result in community_results] == [
        "verified",
        "not_found",
        "verified",
    ]
    assert payload["errors"] == []
    current = payload["artifact_generation"]
    assert isinstance(current, int)
    assert payload["meta"] == {
        "repo": "sample",
        "resolved_via": "explicit",
        "artifact_generation": current,
    }

    stale = await call(
        "batho_verify",
        {
            "repo": "sample",
            "artifact_generation": current + 1,
            "entities": [{"id": entity_id}, {"id": entity_id}],
            "community_ids": [community_id],
        },
    )
    assert stale["artifact_generation"] == current
    assert [result["input_index"] for result in stale["entity_results"]] == [
        0,
        1,
    ]
    assert all(
        result["status"] == "stale_generation"
        for result in stale["entity_results"]
    )
    assert all(
        result["nearest_matches"] == [] for result in stale["entity_results"]
    )
    assert all(
        "canonical_entity_id" not in result
        for result in stale["entity_results"]
    )
    assert [result["status"] for result in stale["community_results"]] == [
        "stale_generation"
    ]
    assert len(stale["errors"]) == 1
    assert "STALE_GENERATION" in stale["errors"][0]


# ---------------------------------------------------------------------------
# MTES-5: engine helper availability + zero-write parity
# ---------------------------------------------------------------------------


def test_mtes5_engine_helpers_available_zero_write_and_parity(
    tmp_path: Path,
) -> None:
    from batho_plugin.rule_engine import (
        validate_plugin_content,
        validate_plugin_file,
    )
    from batho.modules.agent_layer.decision_fragments import (
        merge_and_validate_documents,
    )
    from batho.modules.agent_layer.residuals import (
        RESIDUALS_SCHEMA,
        read_residuals,
        residuals_path,
        validate_residuals_document,
    )
    from batho.modules.enrich.fixture_gate import validate_plugin_batch
    from batho.modules.enrich.plugin_validation import validate_plugin_contents
    from batho.modules.graph.community_decisions import (
        compute_member_digest,
        validate_decisions_document,
    )
    from batho.orchestrator.refine_loop import candidate_state

    parity_dir = tmp_path / "parity"
    parity_dir.mkdir()
    plugin_path = parity_dir / "valid.yaml"
    plugin_path.write_text(_VALID_PLUGIN, encoding="utf-8")
    before = _snapshot_tree(tmp_path)

    inline = validate_plugin_content(_VALID_PLUGIN)
    assert inline["valid"] is True
    assert inline["plugin_file"] == "<inline>"
    assert inline["schema_version"] == "bsg-plugin.v2"
    assert inline["rule_count"] == 0
    assert inline["errors"] == []
    assert set(inline) == {
        "valid",
        "plugin_file",
        "schema_version",
        "rule_count",
        "warnings",
        "errors",
        "conflict_warnings",
        "depends_on",
    }
    assert validate_plugin_content(_VALID_PLUGIN, strict=True) == inline
    from_file = validate_plugin_file(plugin_path)
    from_content = validate_plugin_content(
        _VALID_PLUGIN, source_name=str(plugin_path)
    )
    assert from_file == from_content
    assert from_file["valid"] is True
    assert from_file["plugin_file"] == str(plugin_path)
    assert _snapshot_tree(tmp_path) == before

    batch_dir = tmp_path / "batch"
    batch_dir.mkdir()
    before_batch = _snapshot_tree(batch_dir)
    batch = validate_plugin_batch(
        [("valid.yaml", _VALID_PLUGIN)],
        batch_dir,
        validate_fixtures=False,
    )
    contents = validate_plugin_contents(
        [("valid.yaml", _VALID_PLUGIN)],
        batch_dir,
        validate_fixtures=False,
    )
    assert contents == batch
    assert len(batch) == 1
    assert batch[0]["valid"] is True
    assert batch[0]["degraded"] is True
    assert batch[0]["fixture_result"] is None
    assert _snapshot_tree(batch_dir) == before_batch
    assert not (batch_dir / ".batho").exists()

    row = {
        "community_id": 0,
        "name": "c",
        "member_entity_ids": ["e1", "e2"],
        "entity_count": 2,
        "file_count": 1,
        "top_entities": ["e1"],
        "description": "",
        "file_paths": ["a.py"],
        "is_singleton": False,
        "absorbed_into": None,
        "heuristic_label": "c",
        "parent_id": None,
        "level": 0,
        "llm_label": None,
        "label_source": None,
        "label_input_hash": None,
        "label_model": None,
    }
    clean = validate_decisions_document(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [
                {
                    "community_id": 0,
                    "name": "Renamed",
                    "member_digest": compute_member_digest(["e1", "e2"]),
                }
            ],
        },
        [row],
    )
    assert clean["valid"] is True
    assert clean["errors"] == []
    assert clean["counts"] == {"labels": 1, "merges": 0, "splits": 0}
    drifted = validate_decisions_document(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [
                {
                    "community_id": 0,
                    "name": "Renamed",
                    "member_digest": compute_member_digest(["other"]),
                }
            ],
        },
        [row],
    )
    assert drifted["valid"] is True
    assert drifted["errors"] == []
    assert drifted["skipped_entries"] == [
        {
            "kind": "label",
            "index": 0,
            "reason": "membership-drifted",
        }
    ]
    assert drifted["warnings"]

    merged = merge_and_validate_documents(
        None,
        [
            (
                "fragments/f.json",
                {
                    "schema_version": "batho.community_decisions.v2",
                    "labels": [{"community_id": 1, "name": "Only"}],
                },
            )
        ],
    )
    assert merged["valid"] is True
    assert merged["errors"] == []
    assert merged["merged_doc"]["schema"] == "batho.community_decisions.v2"
    assert merged["entry_sources"] == {("label", 0): "fragments/f.json"}
    conflict = merge_and_validate_documents(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [{"community_id": 0, "name": "Dup"}],
        },
        [
            (
                "fragments/f.json",
                {
                    "schema_version": "batho.community_decisions.v2",
                    "labels": [{"community_id": 0, "name": "Dup"}],
                },
            )
        ],
    )
    assert conflict["valid"] is False
    assert len(conflict["conflicts"]) == 1
    assert conflict["errors"]

    candidate_root = tmp_path / "candidate"
    plugin_dir = candidate_root / ".batho" / "agent" / "plugins"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "candidate.yaml").write_text(
        _VALID_PLUGIN, encoding="utf-8"
    )
    before_candidate = _snapshot_tree(candidate_root)
    state = candidate_state(candidate_root)
    assert state["pending_files"] == ["candidate.yaml"]
    assert state["pending_hashes"]
    assert state["plugin_dir"] == ".batho/agent/plugins"
    assert state["baseline_source"] == {"kind": "none", "hash_count": 0}
    assert state["journal_available"] is False
    assert _snapshot_tree(candidate_root) == before_candidate

    residuals_root = tmp_path / "residuals"
    residuals_root.mkdir()
    before_residuals = _snapshot_tree(residuals_root)
    assert read_residuals(residuals_root) == {
        "present": False,
        "schema": None,
        "residuals": [],
        "warnings": [],
    }
    assert _snapshot_tree(residuals_root) == before_residuals
    assert not (residuals_root / ".batho").exists()
    document = {
        "schema": RESIDUALS_SCHEMA,
        "updated_at": "2026-12-19T00:00:00Z",
        "session": "s1",
        "residuals": [
            {
                "kind": "gap",
                "ref": "noise",
                "reason": "accepted",
                "ownership": "ManualReview",
                "session": "s1",
            }
        ],
    }
    assert validate_residuals_document(document) == []
    path = residuals_path(residuals_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    before_read = _snapshot_tree(residuals_root)
    loaded = read_residuals(residuals_root)
    assert loaded["present"] is True
    assert loaded["schema"] == RESIDUALS_SCHEMA
    assert loaded["residuals"] == document["residuals"]
    assert loaded["warnings"] == []
    assert _snapshot_tree(residuals_root) == before_read
    invalid_root = tmp_path / "residuals-invalid"
    invalid_root.mkdir()
    bad_path = residuals_path(invalid_root)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{not json", encoding="utf-8")
    assert read_residuals(invalid_root)["schema"] == "invalid"


# ---------------------------------------------------------------------------
# MTES-6: sessions-disabled matrix, capabilities, deterministic CLI JSON
# ---------------------------------------------------------------------------


def test_mtes6_sessions_disabled_counts_per_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})

    default_exposed = _names(create_app(root=str(tmp_path), profile="default"))
    assert len(default_exposed) == 23
    assert default_exposed == sorted(_DEFAULT_EXPOSED_SET - _SESSION_SET)
    assert "batho_session" not in default_exposed
    assert "batho_session_status" not in default_exposed

    default_registered = _names(
        create_app(
            root=str(tmp_path), profile="default", disabled_tools=set()
        )
    )
    assert len(default_registered) == 27
    assert default_registered == sorted(_DEFAULT_SET - _SESSION_SET)

    for profile, expected_count in (
        ("harness", 16),
        ("harness-apply", 18),
        ("all", 40),
    ):
        names = _names(create_app(root=str(tmp_path), profile=profile))
        expected = sorted(frozenset(PROFILE_TOOLS[profile]) - _SESSION_SET)
        assert len(names) == expected_count, profile
        assert names == expected, profile
        assert "batho_session" not in names
        assert "batho_session_status" not in names
        assert _MERGED_SET <= set(names)


@pytest.mark.asyncio
async def test_mtes6_capabilities_reports_effective_tools_per_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config(monkeypatch, {})
    default_app = create_app(root=str(tmp_path), profile="default")
    default_names = sorted(tool.name for tool in await default_app.list_tools())
    assert "batho_capabilities" not in default_names

    for profile, expected_count in (
        ("harness", 18),
        ("harness-apply", 20),
        ("all", 42),
    ):
        app = create_app(
            root=str(tmp_path), profile=profile, disabled_tools=set()
        )
        tools = {tool.name: tool for tool in await app.list_tools()}
        assert len(tools) == expected_count, profile
        result = await app.call_tool("batho_capabilities", {})
        assert not result.is_error, result.content[0].text if result.content else profile
        payload = result.structured_content
        Draft202012Validator(tools["batho_capabilities"].output_schema).validate(
            payload
        )
        assert payload["artifact"] == {"available": False}
        server = payload["server"]
        assert server["profile"] == profile
        assert server["tool_count"] == expected_count
        assert server["tool_names"] == sorted(tools)
        assert server["tool_names"] == sorted(
            frozenset(PROFILE_TOOLS[profile])
        )
        assert _MERGED_SET <= set(server["tool_names"])
        assert "batho_capabilities" in server["tool_names"]

    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    disabled_app = create_app(
        root=str(tmp_path), profile="harness", disabled_tools=set()
    )
    disabled_result = await disabled_app.call_tool("batho_capabilities", {})
    assert not disabled_result.is_error
    disabled_server = disabled_result.structured_content["server"]
    assert disabled_server["profile"] == "harness"
    assert disabled_server["tool_count"] == 16
    assert disabled_server["tool_names"] == sorted(
        frozenset(PROFILE_TOOLS["harness"]) - _SESSION_SET
    )


def test_mtes6_cli_list_tools_json_deterministic_all_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import batho.cli.mcp as cli_mcp
    import batho.install as install_mod
    import batho.mcp.server as server_mod

    _patch_config(monkeypatch, {})
    called: list[str] = []
    monkeypatch.setattr(
        server_mod, "run_server", lambda **k: called.append("run_server")
    )
    monkeypatch.setattr(
        install_mod, "auto_sync_if_needed", lambda **k: called.append("sync")
    )

    expected_by_profile = {
        "default": _DEFAULT_EXPOSED_SET,
        "harness": _HARNESS_SET,
        "harness-apply": _HARNESS_APPLY_SET,
        "all": _ALL_SET,
    }
    for profile, expected in expected_by_profile.items():
        args = _cli_args(tmp_path, profile=profile, list_tools=True, json=True)
        assert cli_mcp.cmd_mcp(args) == 0
        first = capsys.readouterr().out
        assert cli_mcp.cmd_mcp(args) == 0
        second = capsys.readouterr().out
        assert first == second, profile
        assert called == []
        descriptors = json.loads(first)
        assert isinstance(descriptors, list)
        names = [item["name"] for item in descriptors]
        assert names == sorted(expected), profile
        assert names == sorted(names)
        by_name = {item["name"]: item for item in descriptors}
        if profile == "default":
            assert not (set(names) & _MERGED_SET)
            assert "batho_build" not in names
        else:
            assert _MERGED_SET <= set(names)
            if profile == "all":
                assert "batho_build" in names
            else:
                assert "batho_build" not in names
        for name in MERGED_TOOL_NAMES:
            if name in by_name:
                assert by_name[name]["profiles"] == [
                    "harness",
                    "harness-apply",
                    "all",
                ]
        for item in descriptors:
            assert isinstance(item["title"], str) and item["title"].strip()
            assert isinstance(item["outputSchema"], dict)
            assert item["outputSchema"]

    _patch_config(monkeypatch, {"mcp": {"sessions": {"enabled": False}}})
    disabled_args = _cli_args(
        tmp_path, profile="harness", list_tools=True, json=True
    )
    assert cli_mcp.cmd_mcp(disabled_args) == 0
    disabled_first = capsys.readouterr().out
    assert cli_mcp.cmd_mcp(disabled_args) == 0
    disabled_second = capsys.readouterr().out
    assert disabled_first == disabled_second
    disabled_names = [
        item["name"] for item in json.loads(disabled_first)
    ]
    assert disabled_names == sorted(_HARNESS_SET - _SESSION_SET)
    assert len(disabled_names) == 16
    assert "batho_session" not in disabled_names
    assert "batho_session_status" not in disabled_names


# ---------------------------------------------------------------------------
# MTES-8: gate artifacts + approved/implemented candidate alignment
# ---------------------------------------------------------------------------


def test_mtes8_gate_artifacts_and_approved_candidates_aligned() -> None:
    assert ANALYSIS_REPORT.is_file()
    report = ANALYSIS_REPORT.read_text(encoding="utf-8")
    assert "GO — full Phase A" in report
    assert "all 13 merged candidates approved" in report
    assert "Phase B/C **NO**" in report
    assert "supersedes Run 1 PARTIAL GO" in report
    for tool_name in MERGED_TOOL_NAMES:
        assert tool_name in report, tool_name
    assert (
        DOCS_LOCAL / "tasks" / "task-52-spec02-gate-session-analysis.md"
    ).is_file()
    assert (
        DOCS_LOCAL / "tasks" / "task-72-spec02-final-integration-acceptance.md"
    ).is_file()

    import batho.mcp.merged as merged_pkg

    discovered = merged_pkg._discover_merged_modules()
    assert len(discovered) == 13
    declared: set[str] = set()
    for _module_name, _module, tool_names, register in discovered:
        assert isinstance(tool_names, tuple) and tool_names
        assert callable(register)
        declared.update(tool_names)
    assert declared == set(MERGED_TOOL_NAMES)

    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )
    assert "uv run pytest" in ci
    assert "--timeout=60" in ci


# ---------------------------------------------------------------------------
# MTES-10: regression suite inventory + default profile surface integrity
# ---------------------------------------------------------------------------


def test_mtes10_regression_suite_inventory_and_surface_integrity() -> None:
    assert len(LEGACY_TOOL_NAMES) == 27
    assert len(SESSION_TOOL_NAMES) == 2
    assert len(MERGED_TOOL_NAMES) == 13
    assert len(ALL_TOOL_NAMES) == 42
    assert len(set(ALL_TOOL_NAMES)) == 42
    assert not (_LEGACY_SET & _SESSION_SET)
    assert not (_LEGACY_SET & _MERGED_SET)
    assert not (_SESSION_SET & _MERGED_SET)
    assert _DEFAULT_SET == _LEGACY_SET | _SESSION_SET
    assert _ALL_SET == _LEGACY_SET | _SESSION_SET | _MERGED_SET
    for profile in ("default", "harness", "harness-apply", "all"):
        assert _SESSION_SET <= frozenset(PROFILE_TOOLS[profile]), profile
        if profile != "default":
            assert _MERGED_SET <= frozenset(PROFILE_TOOLS[profile]), profile
    assert not (_MERGED_SET & frozenset(PROFILE_TOOLS["default"]))

    for filename in (
        "test_tool_definition_compat.py",
        "test_profiles_gating.py",
        "test_adoption_support.py",
        "test_output_schemas.py",
    ):
        assert (TESTS_MCP / filename).is_file(), filename
    for tool_name in MERGED_TOOL_NAMES:
        assert (TESTS_MCP / f"test_{tool_name}.py").is_file(), tool_name
    for relative in _ENGINE_HELPER_TEST_FILES:
        assert (REPO_ROOT / relative).is_file(), relative
