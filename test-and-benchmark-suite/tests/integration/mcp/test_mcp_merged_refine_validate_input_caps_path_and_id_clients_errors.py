"""tests/integration/mcp/test_mcp_merged_refine_validate_input_caps_path_and_id_clients_errors.py — behaviour-split from tests/integration/mcp/test_mcp_merged_refine_validate.py."""

from __future__ import annotations

import hashlib

import json

import os

from pathlib import Path

from typing import Any

import pytest

from fastmcp import FastMCP

from jsonschema import Draft202012Validator

from batho.mcp.merged import MergedToolContext

from batho.mcp.merged import refine_validate as refine_validate_module

from batho.mcp.profiles import PROFILE_TOOLS

from batho.mcp.registry import RepoRegistry

from batho.mcp.server import create_app

from batho.modules.graph.community_decisions import compute_bundle_hash

from batho.orchestrator.build import BuildOptions, run_build

from tests.support.community_digest import community_digest_map
from tests.integration.mcp.test_mcp_merged_refine_validate import _build_repo
from tests.integration.mcp.test_mcp_merged_refine_validate import _file
from tests.integration.mcp.test_mcp_merged_refine_validate import _live_community_rows
from tests.integration.mcp.test_mcp_merged_refine_validate import _make_app_for
from tests.integration.mcp.test_mcp_merged_refine_validate import _quiet_logs
from tests.integration.mcp.test_mcp_merged_refine_validate import _snapshot
from tests.integration.mcp.test_mcp_merged_refine_validate import _v2_fragment_doc
from tests.integration.mcp.test_mcp_merged_refine_validate import _v2_label_doc
from tests.integration.mcp.test_mcp_merged_refine_validate import app_and_repo
from tests.integration.mcp.test_mcp_merged_refine_validate import built_repo

V2 = "batho.community_decisions.v2"

V1 = "batho.community_decisions.v1"

VALID_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_valid
name: Inline Valid
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-one
    name: tag-one
    description: tags hash_token0 in auth.py
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/auth.py"]
      name_patterns: ["hash_token0*"]
    actions:
      metadata:
        bsg.domain: demo
"""

BROAD_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_broad
name: Inline Broad
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-all
    name: tag-all
    description: matches every sampled entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.domain: broad
"""

ZERO_HIT_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_zero
name: Inline Zero
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-none
    name: tag-none
    description: matches no artifact entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/*.zig"]
    actions:
      metadata:
        bsg.domain: none
"""

INVALID_SCHEMA_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_bad
name: Inline Bad
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-priority
    name: bad-priority
    description: priority has the wrong type
    severity: warning
    priority: not-an-integer
    enabled: true
    matchers:
      file_patterns: ["**/auth.py"]
    actions:
      metadata:
        bsg.bad: true
"""











@pytest.mark.asyncio
@pytest.mark.parametrize(
    "files_kwargs",
    [
        {"files": []},
        {"files": [_file(f"f{i}.yaml", "plugin", VALID_PLUGIN) for i in range(51)]},
        {"files": [_file("big.yaml", "plugin", "x" * (1024 * 1024 + 1))]},
        {"files": [_file("", "plugin", VALID_PLUGIN)]},
        {"files": [_file("x" * 513, "plugin", VALID_PLUGIN)]},
        {"files": [_file("bad\x00name.yaml", "plugin", VALID_PLUGIN)]},
        {"files": [_file("/abs/path.yaml", "plugin", VALID_PLUGIN)]},
        {"files": [_file("C:\\abs\\path.yaml", "plugin", VALID_PLUGIN)]},
        {"files": [_file("../escape.yaml", "plugin", VALID_PLUGIN)]},
        {"files": [_file("a/../b.yaml", "plugin", VALID_PLUGIN)]},
        {
            "files": [
                _file("dup.yaml", "plugin", VALID_PLUGIN),
                _file("dup.yaml", "plugin", VALID_PLUGIN),
            ]
        },
        {"files": [_file("a.yaml", "unknown_kind", VALID_PLUGIN)]},
        {"files": [_file("a.yaml", "plugin", VALID_PLUGIN)], "selectivity": 0},
        {"files": [_file("a.yaml", "plugin", VALID_PLUGIN)], "selectivity": 100.1},
    ],
)
async def test_input_caps_path_and_id_clients_errors(app_and_repo, files_kwargs):
    app, _repo = app_and_repo
    args = {"repo": "sample", **files_kwargs}
    res = await app.call_tool("batho_refine_validate", args)
    assert res.is_error
    assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_stale_generation_pin(app_and_repo):
    app, _repo = app_and_repo
    files = [_file("good.yaml", "plugin", VALID_PLUGIN)]
    ok = await app.call_tool(
        "batho_refine_validate", {"repo": "sample", "files": files}
    )
    assert not ok.is_error
    generation = ok.structured_content["artifact_generation"]
    pinned = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": files,
            "artifact_generation": generation,
        },
    )
    assert not pinned.is_error
    stale = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": files,
            "artifact_generation": generation + 1,
        },
    )
    assert stale.is_error
    assert stale.structured_content["error_type"] == "client_error"
    assert "STALE_GENERATION" in stale.structured_content["message"]
    assert stale.structured_content["details"]["code"] == "STALE_GENERATION"


@pytest.mark.asyncio
async def test_zero_filesystem_writes(tmp_path: Path):
    repo = _build_repo(tmp_path / "writerepo")
    app = _make_app_for(repo, tmp_path)
    agent = repo / ".batho" / "agent"
    (agent / "plugins").mkdir(parents=True, exist_ok=True)
    (agent / "decisions").mkdir(parents=True, exist_ok=True)
    (agent / "plugins" / "existing.yaml").write_text(
        "existing: true\n", encoding="utf-8"
    )
    (agent / "decisions" / "decisions.json").write_text("{}", encoding="utf-8")
    (agent / "journal.jsonl").write_text("", encoding="utf-8")
    cache = repo / ".batho" / "cache"
    review = repo / ".batho" / "review"
    watched = [repo, cache, agent, repo / ".batho" / "artifact", review]
    before = {str(path): _snapshot(path) for path in watched}
    cache_existed = cache.exists()

    v2_doc = _v2_label_doc(repo)
    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("good.yaml", "plugin", VALID_PLUGIN),
                _file("decisions.json", "community_decisions", json.dumps(v2_doc)),
                _file(
                    "fragment.json",
                    "community_decisions",
                    json.dumps(_v2_fragment_doc(repo)),
                ),
            ],
        },
    )
    assert not res.is_error, res.content[0].text
    after = {str(path): _snapshot(path) for path in watched}
    assert after == before
    assert (repo / ".batho" / "cache").exists() is cache_existed
    assert (agent / "journal.jsonl").read_text(encoding="utf-8") == ""
    assert not list((agent / "decisions").glob("fragments"))
    assert not list((agent / "plugins").glob("good.yaml"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,expected_valid,expect_warning",
    [
        (VALID_PLUGIN, True, False),
        (BROAD_PLUGIN, False, False),
        (ZERO_HIT_PLUGIN, True, True),
    ],
)
async def test_plugin_validation_parity_with_refine_apply_dry_run(
    tmp_path: Path, body: str, expected_valid: bool, expect_warning: bool
):
    repo = _build_repo(tmp_path / "parity_repo")
    app = _make_app_for(repo, tmp_path, profile="harness")
    plugin_dir = repo / ".batho" / "agent" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    candidate = plugin_dir / "candidate.yaml"
    candidate.write_text(body, encoding="utf-8")
    try:
        validated = await app.call_tool(
            "batho_refine_validate",
            {
                "repo": "sample",
                "files": [_file("candidate.yaml", "plugin", body)],
            },
        )
        assert not validated.is_error, validated.content[0].text
        file_result = validated.structured_content["file_results"][0]
        assert file_result["valid"] is expected_valid

        applied = await app.call_tool(
            "batho_refine_apply",
            {
                "repo": "sample",
                "dry_run": True,
                "skip_communities": True,
            },
        )
        validation = applied.structured_content["validation"]
        assert validation["passed"] is expected_valid
        if expected_valid:
            assert validation["errors"] == []
            assert file_result["errors"] == []
        else:
            assert validation["errors"]
            assert file_result["errors"]
        if expect_warning:
            warn_texts = [
                warning
                for entry in validation["warnings"]
                for warning in entry.get("warnings", [])
            ]
            assert warn_texts
            assert file_result["warnings"] == warn_texts
            assert any("zero hits" in warning for warning in warn_texts)
        elif expected_valid:
            assert validation["warnings"] == []
            assert file_result["warnings"] == []
    finally:
        if candidate.exists():
            candidate.unlink()


@pytest.mark.asyncio
async def test_mcp_refine_validate_deterministic_output(app_and_repo):
    app, repo = app_and_repo
    args = {
        "repo": "sample",
        "files": [
            _file("b.yaml", "plugin", ZERO_HIT_PLUGIN),
            _file("a.yaml", "plugin", VALID_PLUGIN),
            _file("d.json", "community_decisions", json.dumps(_v2_label_doc(repo))),
            _file("f.json", "community_decisions", json.dumps(_v2_fragment_doc(repo))),
        ],
    }
    first = await app.call_tool("batho_refine_validate", args)
    second = await app.call_tool("batho_refine_validate", args)
    assert not first.is_error and not second.is_error
    assert second.structured_content == first.structured_content
    assert second.content[0].text == first.content[0].text
    canonical_first = json.dumps(
        first.structured_content, sort_keys=True, ensure_ascii=False
    )
    canonical_second = json.dumps(
        second.structured_content, sort_keys=True, ensure_ascii=False
    )
    assert canonical_first == canonical_second


@pytest.mark.asyncio
async def test_schema_title_meta_annotations_and_profile_registration(
    app_and_repo, built_repo: Path, tmp_path_factory: pytest.TempPathFactory
):
    app, repo = app_and_repo
    tools = await app.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_refine_validate" in tool_map
    tool = tool_map["batho_refine_validate"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_refine_validate"
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    annotations = tool.annotations
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False
    assert annotations.openWorldHint is False
    assert annotations.idempotentHint is True
    assert refine_validate_module.TOOL_NAMES == ("batho_refine_validate",)
    input_props = tool.parameters["properties"]
    for key in (
        "files",
        "repo",
        "artifact_generation",
        "selectivity",
        "validate_fixtures",
    ):
        assert key in input_props

    schema = tool.output_schema
    assert schema.get("x-batho-schema-version") == 1
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    payloads: list[dict[str, Any]] = []
    for args in (
        {
            "repo": "sample",
            "files": [_file("good.yaml", "plugin", VALID_PLUGIN)],
        },
        {
            "repo": "sample",
            "files": [_file("good.yaml", "plugin", VALID_PLUGIN)],
            "validate_fixtures": False,
        },
        {
            "repo": "sample",
            "files": [
                _file(
                    "d.json",
                    "community_decisions",
                    json.dumps(_v2_label_doc(repo)),
                )
            ],
        },
    ):
        res = await app.call_tool("batho_refine_validate", args)
        assert not res.is_error, res.content[0].text
        payloads.append(res.structured_content)
    for payload in payloads:
        errors = sorted(validator.iter_errors(payload), key=lambda err: list(err.path))
        assert not errors, "\n".join(
            f"{list(err.path)}: {err.message}" for err in errors
        )

    err_res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [_file("x.yaml", "plugin", VALID_PLUGIN)],
            "selectivity": 0,
        },
    )
    assert err_res.is_error
    err_errors = sorted(
        validator.iter_errors(err_res.structured_content),
        key=lambda err: list(err.path),
    )
    assert not err_errors

    assert "batho_refine_validate" in PROFILE_TOOLS["harness"]
    assert "batho_refine_validate" in PROFILE_TOOLS["harness"]

    cfg_root = tmp_path_factory.mktemp("profile_matrix")
    cfg = cfg_root / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(built_repo))
    for profile in ("harness",):
        prof_app = create_app(
            registry_path=cfg,
            profile=profile,
            disabled_tools=set(),
            sessions_config={"enabled": False},
        )
        names = {t.name for t in await prof_app.list_tools()}
        assert "batho_refine_validate" in names, profile
    gated = FastMCP("gated")
    ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=gated,
    )
    refine_validate_module.register(gated, ctx)
    assert await gated.list_tools() == []
