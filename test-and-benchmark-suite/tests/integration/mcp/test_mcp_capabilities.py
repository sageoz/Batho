"""Tests for task-70 / MT-12: the merged read-only batho_capabilities manifest tool."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho import __version__ as BATHO_VERSION
from batho.core.schemas import (
    DEPRECATED_ENTITY_TYPES,
    DEPRECATED_RELATIONSHIP_TYPES,
    ENTITY_CATEGORIES,
    EntityType,
    RelationshipType,
    SymbolRole,
)
from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import capabilities as capabilities_module
from batho.mcp.metadata import METADATA_FILTER_OPS
from batho.mcp.profiles import profiles_for_tool
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build


@pytest.fixture(scope="module")
def sample_artifact(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("capabilities_fixture") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text(
        "from utils import helper\n" "\n" "def main():\n" "    return helper(1)\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper(x):\n" "    print(x)\n" "    return x\n",
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root))
    assert result.success, f"Build failed: {result.warnings}"
    return root


def _make_app(
    tmp_path: Path,
    root: Path | None = None,
    *,
    profile: str = "harness",
    sessions_config: dict[str, Any] | None = None,
    registry_path: Path | None = None,
    repo_name: str = "sample",
) -> FastMCP:
    cfg = registry_path or (tmp_path / "mcp-repos.json")
    if root is not None and registry_path is None:
        RepoRegistry(config_path=cfg).add(repo_name, str(root))
    params: dict[str, Any] = {
        "profile": profile,
        "disabled_tools": set(),
        "limits": {},
        "sessions_config": sessions_config or {"enabled": False},
    }
    if root is not None:
        params["root"] = str(root)
    if registry_path is not None:
        params["registry_path"] = cfg
    elif root is not None:
        params["registry_path"] = cfg
    else:
        params["registry_path"] = cfg
    return create_app(**params)


async def _call(app: FastMCP, arguments: dict[str, Any] | None = None):
    return await app.call_tool(
        "batho_capabilities", arguments if arguments is not None else {}
    )


async def _tool_map(app: FastMCP) -> dict[str, Any]:
    return {tool.name: tool for tool in await app.list_tools()}


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    out: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            out[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                digest,
            )
    return out


@pytest.mark.asyncio
async def test_no_artifact_succeeds(tmp_path: Path):
    root = tmp_path / "no_artifact"
    root.mkdir()
    app = _make_app(tmp_path, root, sessions_config={"enabled": False})
    res = await _call(app)
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["artifact"] == {"available": False}
    assert payload["metadata_keys"] is None
    assert payload["meta"]["artifact_generation"] == 0
    assert payload["meta"]["resolved_via"] == "root_fallback"
    assert payload["server"]["profile"] == "harness"
    assert payload["server"]["tool_count"] == len(payload["server"]["tool_names"])
    assert payload["server"]["tool_names"] == sorted(payload["server"]["tool_names"])
    assert "batho_capabilities" in payload["server"]["tool_names"]

    tool = (await _tool_map(app))["batho_capabilities"]
    Draft202012Validator(tool.output_schema).validate(payload)


@pytest.mark.asyncio
async def test_no_artifact_unresolvable_repo_degrades(tmp_path: Path):
    cfg = tmp_path / "empty-repos.json"
    app = _make_app(tmp_path, profile="harness", registry_path=cfg)
    res = await _call(app, {"repo": "missing"})
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["artifact"] == {"available": False}
    assert payload["metadata_keys"] is None
    assert payload["meta"]["artifact_generation"] == 0


@pytest.mark.asyncio
async def test_with_artifact_matches_status_and_vocabulary(
    tmp_path: Path, sample_artifact: Path
):
    app = _make_app(tmp_path, sample_artifact)
    res = await _call(app, {"repo": "sample"})
    assert not res.is_error, res.content
    payload = res.structured_content

    status_res = await app.call_tool("batho_status", {"repo": "sample"})
    assert not status_res.is_error, status_res.content
    status = status_res.structured_content

    artifact = payload["artifact"]
    assert artifact["available"] is True
    assert artifact["repo"] == "sample"
    assert artifact["resolved_via"] == "explicit"
    assert artifact["generation"] == status["generation"]
    assert artifact["schema_version"] == status["artifact_schema_version"]
    assert artifact["last_run_uuid"] == status["repos"][0]["latest_run_uuid"]
    assert artifact["tables"] == status["active_tables"]
    assert artifact["count_reconciliation"] == status["count_reconciliation"]
    assert payload["meta"] == {
        "artifact_generation": status["generation"],
        "repo": "sample",
        "resolved_via": "explicit",
    }

    coverage = status["metadata_coverage"]
    metadata_keys = payload["metadata_keys"]
    assert [entry["key"] for entry in metadata_keys] == [
        entry["key"] for entry in coverage["keys"]
    ]
    assert [entry["key"] for entry in metadata_keys] == sorted(
        entry["key"] for entry in metadata_keys
    )
    status_by_key = {entry["key"]: entry for entry in coverage["keys"]}
    for entry in metadata_keys:
        base = status_by_key[entry["key"]]
        assert entry["count"] == base["count"]
        assert entry["coverage_pct"] == base["coverage_pct"]
        assert entry["value_type"] in {
            "string",
            "list",
            "bool",
            "number",
            "mixed",
        }
    by_key = {entry["key"]: entry for entry in metadata_keys}
    if "bsg.language" in by_key:
        assert by_key["bsg.language"]["value_type"] == "string"

    vocabulary = payload["vocabulary"]
    assert vocabulary["entity_types"] == sorted(e.name for e in EntityType)
    assert vocabulary["deprecated_entity_types"] == sorted(
        t.name for t in DEPRECATED_ENTITY_TYPES
    )
    assert vocabulary["entity_categories"] == {
        category.name.lower(): sorted(et.name for et in ENTITY_CATEGORIES[category])
        for category in sorted(ENTITY_CATEGORIES, key=lambda c: c.name.lower())
    }
    assert vocabulary["relationship_types"] == sorted(r.name for r in RelationshipType)
    assert vocabulary["deprecated_relationship_types"] == sorted(
        DEPRECATED_RELATIONSHIP_TYPES
    )
    assert vocabulary["symbol_roles"] == sorted(SymbolRole.__members__.keys())
    assert vocabulary["change_kinds"] == [
        "added",
        "modified",
        "removed",
        "renamed",
    ]
    assert vocabulary["metadata_filter_ops"] == sorted(METADATA_FILTER_OPS)
    assert set(vocabulary["response_formats"]) == {
        "summary",
        "concise",
        "detailed",
    }

    server = payload["server"]
    assert server["version"] == BATHO_VERSION
    assert server["transport"] == "stdio"
    assert server["profile"] == "harness"
    assert server["prompts"] == sorted(server["prompts"])
    assert "explore_codebase" in server["prompts"]
    assert server["resources"] == sorted(server["resources"])
    assert {"batho://schema", "batho://repos", "batho://session"} <= set(
        server["resources"]
    )


@pytest.mark.asyncio
async def test_feature_flags_reflect_config_and_profile(
    tmp_path: Path, sample_artifact: Path, monkeypatch: pytest.MonkeyPatch
):
    import batho.core.config.loader as loader_mod

    def _fake_config(root_dir: Path, auto_create: bool = False) -> dict[str, Any]:
        return {
            "refinement_loop": {
                "enabled": False,
                "mode": "apply",
                "unattended_enabled": True,
            }
        }

    monkeypatch.setattr(loader_mod, "get_config_with_root", _fake_config)
    app = _make_app(tmp_path, sample_artifact)
    res = await _call(app, {"repo": "sample"})
    assert not res.is_error, res.content
    flags = res.structured_content["feature_flags"]
    assert flags["refinement_loop"] == {
        "enabled": False,
        "mode": "apply",
        "unattended_enabled": True,
    }
    assert flags["harness_profile"] is True
    assert flags["streamable_http"] is False
    assert flags["new_tools"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["harness"])
async def test_tools_are_effective_profile_aware(
    tmp_path: Path, sample_artifact: Path, profile: str
):
    app = _make_app(tmp_path, sample_artifact, profile=profile)
    res = await _call(app, {"repo": "sample"})
    assert not res.is_error, res.content
    payload = res.structured_content

    descriptors = {tool.name: tool for tool in await app.list_tools()}
    expected_names = sorted(descriptors)
    server = payload["server"]
    assert server["tool_names"] == expected_names
    assert server["tool_count"] == len(expected_names)
    assert [entry["name"] for entry in payload["tools"]] == expected_names
    for entry in payload["tools"]:
        descriptor = descriptors[entry["name"]]
        assert entry["title"] == descriptor.title
        assert entry["read_only"] == descriptor.annotations.readOnlyHint
        assert entry["profiles"] == list(profiles_for_tool(entry["name"]))
        assert entry["output_schema"] == bool(descriptor.output_schema)
    if profile == "harness":
        assert "batho_session" not in expected_names
        assert "graph_overview" not in expected_names
    if profile == "all":
        assert {"batho_capabilities", "graph_overview", "batho_build"} <= set(
            expected_names
        )


@pytest.mark.asyncio
async def test_sessions_setting_reflected_in_tools(
    tmp_path: Path, sample_artifact: Path
):
    enabled = _make_app(
        tmp_path,
        sample_artifact,
        sessions_config={
            "enabled": True,
            "store_path": str(tmp_path / "sessions.db"),
        },
    )
    disabled = _make_app(tmp_path, sample_artifact, sessions_config={"enabled": False})
    enabled_payload = (await _call(enabled, {"repo": "sample"})).structured_content
    disabled_payload = (await _call(disabled, {"repo": "sample"})).structured_content
    assert "batho_session" in enabled_payload["server"]["tool_names"]
    assert "batho_session_status" in enabled_payload["server"]["tool_names"]
    assert "batho_session" not in disabled_payload["server"]["tool_names"]
    assert "batho_session_status" not in disabled_payload["server"]["tool_names"]
    assert disabled_payload["server"]["tool_count"] == len(
        disabled_payload["server"]["tool_names"]
    )


@pytest.mark.asyncio
async def test_deterministic_schema_and_no_writes(
    tmp_path: Path, sample_artifact: Path
):
    app = _make_app(tmp_path, sample_artifact)
    tool = (await _tool_map(app))["batho_capabilities"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.meta["batho.toolset"] == "diagnostics"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    annotations = tool.annotations
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False
    assert annotations.openWorldHint is False
    assert annotations.idempotentHint is True
    assert capabilities_module.TOOL_NAMES == ("batho_capabilities",)

    schema = tool.output_schema
    assert schema.get("x-batho-schema-version") == 1
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    before = _snapshot_tree(sample_artifact)
    first = await _call(app, {"repo": "sample"})
    second = await _call(app, {"repo": "sample"})
    after = _snapshot_tree(sample_artifact)
    assert after == before
    assert not first.is_error and not second.is_error
    assert json.dumps(
        first.structured_content, sort_keys=True, ensure_ascii=False
    ) == json.dumps(second.structured_content, sort_keys=True, ensure_ascii=False)
    assert first.content[0].text == second.content[0].text
    errors = sorted(
        validator.iter_errors(first.structured_content),
        key=lambda err: list(err.path),
    )
    assert not errors, "\n".join(f"{list(err.path)}: {err.message}" for err in errors)


@pytest.mark.asyncio
async def test_output_schema_uses_single_type_anyof_branches(
    tmp_path: Path, sample_artifact: Path
):
    app = _make_app(tmp_path, sample_artifact)
    tool = (await _tool_map(app))["batho_capabilities"]
    schema = tool.output_schema

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            assert not isinstance(node.get("type"), list), node
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(schema)
    props = schema["anyOf"][0]["properties"]
    expected = {
        ("artifact", "repo"): "string",
        ("artifact", "resolved_via"): "string",
        ("artifact", "generation"): "integer",
        ("artifact", "schema_version"): "string",
        ("artifact", "last_run_uuid"): "string",
        ("meta", "artifact_generation"): "integer",
        ("meta", "repo"): "string",
        ("meta", "resolved_via"): "string",
    }
    for (section, field), type_name in expected.items():
        node = props[section]["properties"][field]
        assert node.get("type") is None
        assert [branch["type"] for branch in node["anyOf"]] == [type_name, "null"]
    metadata_keys = props["metadata_keys"]
    assert metadata_keys.get("type") is None
    assert [branch["type"] for branch in metadata_keys["anyOf"]] == ["array", "null"]
    assert metadata_keys["anyOf"][0]["items"] == capabilities_module._METADATA_KEY_SCHEMA


def test_profile_registration_and_gate(tmp_path: Path, sample_artifact: Path):
    names = {
        tool.name
        for tool in asyncio.run(
            _make_app(tmp_path, sample_artifact, profile="harness").list_tools()
        )
    }
    assert "batho_capabilities" in names

    app = FastMCP("gated")
    ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=app,
    )
    capabilities_module.register(app, ctx)
    assert asyncio.run(app.list_tools()) == []
