"""Tests for task-71 / MT-13: the merged read-only batho_refine_validate tool."""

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
from batho.modules.agent_layer.decision_fragments import community_digest_map
from batho.modules.graph.community_decisions import compute_bundle_hash
from batho.orchestrator.build import BuildOptions, run_build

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


@pytest.fixture(autouse=True)
def _quiet_logs():
    from batho.utils.logging import configure_logging

    configure_logging(quiet=True)


def _build_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir()
    (root / "app").mkdir()
    (root / "src" / "auth.py").write_text(
        "\n\n".join(
            (
                f"def hash_token{i}(t):\n"
                + ("    return t\n" if i == 0 else f"    return hash_token{i - 1}(t)\n")
            )
            for i in range(10)
        ),
        encoding="utf-8",
    )
    (root / "src" / "extra.py").write_text(
        "\n\n".join(
            (
                f"def audit_log{i}(m):\n"
                + ("    return m\n" if i == 0 else f"    return audit_log{i - 1}(m)\n")
            )
            for i in range(10)
        ),
        encoding="utf-8",
    )
    (root / "app" / "billing.py").write_text(
        "\n\n".join(
            (
                f"def charge{i}(a):\n"
                + ("    return a\n" if i == 0 else f"    return charge{i - 1}(a)\n")
            )
            for i in range(10)
        ),
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root))
    assert result.success, f"Build failed: {result.warnings}"
    return root


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _build_repo(tmp_path_factory.mktemp("refine_validate") / "repo")


@pytest.fixture
def app_and_repo(
    tmp_path: Path,
    built_repo: Path,
) -> tuple[FastMCP, Path]:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(built_repo))
    app = create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )
    return app, built_repo


def _make_app_for(repo: Path, cfg_dir: Path, profile: str = "harness") -> FastMCP:
    cfg = cfg_dir / "mcp-repos.json"
    registry = RepoRegistry(config_path=cfg)
    registry.add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )


def _snapshot(root: Path) -> dict[str, tuple[str, int, int]]:
    snap: dict[str, tuple[str, int, int]] = {}
    if not root.exists():
        return snap
    for current, dirs, files in os.walk(root, topdown=True):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        current_path = Path(current)
        rel_dir = current_path.relative_to(root).as_posix()
        snap[rel_dir + "/"] = ("dir", 0, 0)
        for name in sorted(files):
            path = current_path / name
            stat = path.lstat()
            snap[path.relative_to(root).as_posix()] = (
                "file",
                stat.st_size,
                stat.st_mtime_ns,
            )
    return snap


def _live_community_rows(repo: Path) -> list[dict[str, Any]]:
    from batho.mcp.community_summaries import load_communities

    rows = load_communities(repo / ".batho" / "artifact")
    live = [
        row for row in rows if row.get("absorbed_into") is None
    ]
    return sorted(live or rows, key=lambda row: row.get("community_id", 0))


def _v2_label_doc(repo: Path, *, name: str = "Validated Label") -> dict[str, Any]:
    rows = _live_community_rows(repo)
    assert rows, "built fixture must yield communities"
    digests = community_digest_map(rows)
    target = rows[0]["community_id"]
    return {
        "schema": V2,
        "labels": [{
            "community_id": target,
            "name": name,
            "member_digest": digests[target],
        }],
    }


def _v2_fragment_doc(repo: Path) -> dict[str, Any]:
    rows = _live_community_rows(repo)
    assert rows, "built fixture must yield communities"
    digests = community_digest_map(rows)
    target = rows[0]["community_id"]
    return {
        "schema_version": V2,
        "labels": [{
            "community_id": target,
            "name": "Fragment Label",
            "member_digest": digests[target],
        }],
    }


def _file(path: str, kind: str, content: str) -> dict[str, str]:
    return {"path": path, "kind": kind, "content": content}


@pytest.mark.asyncio
async def test_valid_plugin_schema_and_fixture_gate(app_and_repo):
    app, _repo = app_and_repo
    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [_file("proposed/good.yaml", "plugin", VALID_PLUGIN)],
        },
    )
    assert not res.is_error, res.content[0].text
    payload = res.structured_content
    assert payload["valid"] is True
    assert payload["journal_written"] is False
    assert payload["published"] is False
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["artifact_generation"] == payload["artifact_generation"]
    result = payload["file_results"][0]
    assert result["path"] == "proposed/good.yaml"
    assert result["kind"] == "plugin"
    assert result["valid"] is True
    assert result["errors"] == []
    assert result["degraded"] is False
    assert result["schema_version"] == "bsg-plugin.v2"
    assert result["rule_count"] == 1
    assert result["estimated_hits"].get("tag-one", 0) >= 1
    assert result["fixture_result"]["passed"] is True
    assert result["fixture_result"]["rules"][0]["verdict"] in {"pass", "warn"}
    assert result["selectivity"]["passed"] is True
    assert result["selectivity"]["sample_size"] == (
        result["fixture_result"]["sample_size"]
    )
    text = res.content[0].text
    assert "journal_written: false" in text
    assert "published: false" in text


@pytest.mark.asyncio
async def test_invalid_plugins_schema_selectivity_and_zero_hit_warn(app_and_repo):
    app, _repo = app_and_repo
    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("a.yaml", "plugin", INVALID_SCHEMA_PLUGIN),
                _file("b.yaml", "plugin", BROAD_PLUGIN),
                _file("c.yaml", "plugin", ZERO_HIT_PLUGIN),
            ],
        },
    )
    assert not res.is_error
    payload = res.structured_content
    assert payload["valid"] is False
    results = {item["path"]: item for item in payload["file_results"]}

    schema_bad = results["a.yaml"]
    assert schema_bad["valid"] is False
    assert schema_bad["errors"]
    assert schema_bad["fixture_result"] is None

    broad = results["b.yaml"]
    assert broad["valid"] is False
    assert broad["fixture_result"]["passed"] is False
    assert broad["fixture_result"]["selectivity_passed"] is False
    assert broad["selectivity"]["passed"] is False
    assert broad["fixture_result"]["rules"][0]["verdict"] == "fail"
    assert any("selectivity" in reason for reason in broad["fixture_result"]["rules"][0]["reasons"])
    assert any("selectivity" in error for error in broad["errors"])

    zero = results["c.yaml"]
    assert zero["valid"] is True
    assert zero["fixture_result"]["passed"] is True
    assert zero["fixture_result"]["rules"][0]["verdict"] == "warn"
    assert zero["estimated_hits"] == {"tag-none": 0}
    assert zero["selectivity"]["passed"] is True
    assert any("zero hits" in warning for warning in zero["warnings"])


@pytest.mark.asyncio
async def test_validate_fixtures_false_degraded(app_and_repo, monkeypatch):
    app, _repo = app_and_repo
    import importlib

    fixture_gate_module = importlib.import_module(
        "batho.modules.enrich.fixture_gate"
    )

    def _fail_load(*_args, **_kwargs):
        raise AssertionError("fixture gate must not load in degraded mode")

    monkeypatch.setattr(
        fixture_gate_module, "load_gate_sample_graph", _fail_load
    )
    monkeypatch.setattr(fixture_gate_module, "load_gate_builtins", _fail_load)

    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("ok.yaml", "plugin", VALID_PLUGIN),
                _file("bad.yaml", "plugin", INVALID_SCHEMA_PLUGIN),
            ],
            "validate_fixtures": False,
        },
    )
    assert not res.is_error
    payload = res.structured_content
    assert payload["valid"] is False
    ok, bad = payload["file_results"]
    assert ok["valid"] is True
    assert ok["degraded"] is True
    assert ok["fixture_result"] is None
    assert ok["selectivity"] is None
    assert ok["estimated_hits"] == {}
    assert bad["valid"] is False
    assert bad["degraded"] is True
    assert bad["fixture_result"] is None
    assert bad["errors"]


@pytest.mark.asyncio
async def test_community_decisions_v2_v1_fragment_and_drift(app_and_repo):
    app, repo = app_and_repo
    rows = _live_community_rows(repo)
    digests = community_digest_map(rows)
    target = rows[0]["community_id"]

    v2_doc = _v2_label_doc(repo)
    fragment_doc = _v2_fragment_doc(repo)
    v1_doc = {
        "schema": V1,
        "based_on_label_input_hash": compute_bundle_hash(rows),
        "labels": [{"community_id": target, "name": "V1 Label"}],
    }
    v1_stale = {
        "schema": V1,
        "based_on_label_input_hash": "0" * 32,
        "labels": [{"community_id": target, "name": "V1 Stale"}],
    }
    drift_doc = {
        "schema": V2,
        "labels": [{
            "community_id": target,
            "name": "Drifted Label",
            "member_digest": "0" * 16,
        }],
    }
    structural_bad = {
        "schema": V2,
        "labels": [
            {
                "community_id": target,
                "name": "Duplicate One",
                "member_digest": digests[target],
            },
            {
                "community_id": target,
                "name": "Duplicate Two",
                "member_digest": digests[target],
            },
        ],
    }

    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("decisions/v2.json", "community_decisions", json.dumps(v2_doc)),
                _file(
                    "decisions/fragment.json",
                    "community_decisions",
                    json.dumps(fragment_doc),
                ),
                _file("decisions/v1.json", "community_decisions", json.dumps(v1_doc)),
                _file(
                    "decisions/v1_stale.json",
                    "community_decisions",
                    json.dumps(v1_stale),
                ),
                _file(
                    "decisions/drift.json",
                    "community_decisions",
                    json.dumps(drift_doc),
                ),
                _file(
                    "decisions/bad.json",
                    "community_decisions",
                    json.dumps(structural_bad),
                ),
            ],
        },
    )
    assert not res.is_error, res.content[0].text
    payload = res.structured_content
    assert payload["valid"] is False
    results = {item["path"]: item for item in payload["file_results"]}
    assert [item["path"] for item in payload["file_results"]] == [
        "decisions/v2.json",
        "decisions/fragment.json",
        "decisions/v1.json",
        "decisions/v1_stale.json",
        "decisions/drift.json",
        "decisions/bad.json",
    ]

    v2_out = results["decisions/v2.json"]
    assert v2_out["valid"] is True
    assert v2_out["schema_version"] == V2
    assert v2_out["counts"] == {"labels": 1, "merges": 0, "splits": 0}
    assert v2_out["fixture_result"] is None
    assert v2_out["degraded"] is False
    assert v2_out["estimated_hits"] == {}

    frag_out = results["decisions/fragment.json"]
    assert frag_out["valid"] is True
    assert frag_out["schema_version"] == V2
    assert frag_out["counts"] == {"labels": 1, "merges": 0, "splits": 0}

    v1_out = results["decisions/v1.json"]
    assert v1_out["valid"] is True
    assert v1_out["schema_version"] == V1

    stale_out = results["decisions/v1_stale.json"]
    assert stale_out["valid"] is False
    assert any("stale_decisions" in error for error in stale_out["errors"])

    drift_out = results["decisions/drift.json"]
    assert drift_out["valid"] is True
    assert drift_out["warnings"]
    assert len(drift_out["drift_entries"]) == 1
    assert len(drift_out["skipped_entries"]) == 1
    assert drift_out["skipped_entries"][0]["kind"] == "label"

    bad_out = results["decisions/bad.json"]
    assert bad_out["valid"] is False
    assert any("duplicate community_id" in error for error in bad_out["errors"])


@pytest.mark.asyncio
async def test_community_decisions_missing_table_is_per_file_error(tmp_path: Path):
    from tests.cli.test_enrich_modules import _seed_multi_artifact

    repo = tmp_path / "nocomm"
    repo.mkdir()
    _seed_multi_artifact(repo)
    app = _make_app_for(repo, tmp_path)
    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [_file("d.json", "community_decisions", json.dumps({"schema": V2}))],
        },
    )
    assert not res.is_error
    payload = res.structured_content
    assert payload["valid"] is False
    result = payload["file_results"][0]
    assert result["valid"] is False
    assert any("communities table" in error for error in result["errors"])


@pytest.mark.asyncio
async def test_mixed_batch_order_and_independence(app_and_repo):
    app, repo = app_and_repo
    v2_doc = _v2_label_doc(repo)
    files = [
        _file("z/plugin.yaml", "plugin", VALID_PLUGIN),
        _file("m/decisions.json", "community_decisions", json.dumps(v2_doc)),
        _file("a/broad.yaml", "plugin", BROAD_PLUGIN),
        _file("b/fragment.json", "community_decisions", json.dumps(_v2_fragment_doc(repo))),
    ]
    res = await app.call_tool(
        "batho_refine_validate", {"repo": "sample", "files": files}
    )
    assert not res.is_error
    payload = res.structured_content
    assert [item["path"] for item in payload["file_results"]] == [
        "z/plugin.yaml",
        "m/decisions.json",
        "a/broad.yaml",
        "b/fragment.json",
    ]
    by_path = {item["path"]: item for item in payload["file_results"]}
    assert by_path["z/plugin.yaml"]["valid"] is True
    assert by_path["m/decisions.json"]["valid"] is True
    assert by_path["a/broad.yaml"]["valid"] is False
    assert by_path["b/fragment.json"]["valid"] is True
    assert payload["valid"] is False

    ok_res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("z/plugin.yaml", "plugin", VALID_PLUGIN),
                _file("m/decisions.json", "community_decisions", json.dumps(v2_doc)),
            ],
        },
    )
    assert not ok_res.is_error
    assert ok_res.structured_content["valid"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "files_kwargs",
    [
        {"files": []},
        {
            "files": [
                _file(f"f{i}.yaml", "plugin", VALID_PLUGIN) for i in range(51)
            ]
        },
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
    (agent / "plugins" / "existing.yaml").write_text("existing: true\n", encoding="utf-8")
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
    app = _make_app_for(repo, tmp_path, profile="harness-apply")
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
            "refine_apply",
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
async def test_determinism(app_and_repo):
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
        errors = sorted(
            validator.iter_errors(payload), key=lambda err: list(err.path)
        )
        assert not errors, "\n".join(
            f"{list(err.path)}: {err.message}" for err in errors
        )

    err_res = await app.call_tool(
        "batho_refine_validate",
        {"repo": "sample", "files": [_file("x.yaml", "plugin", VALID_PLUGIN)], "selectivity": 0},
    )
    assert err_res.is_error
    err_errors = sorted(
        validator.iter_errors(err_res.structured_content),
        key=lambda err: list(err.path),
    )
    assert not err_errors

    assert "batho_refine_validate" in PROFILE_TOOLS["harness"]
    assert "batho_refine_validate" in PROFILE_TOOLS["harness-apply"]
    assert "batho_refine_validate" in PROFILE_TOOLS["all"]
    assert "batho_refine_validate" not in PROFILE_TOOLS["default"]

    cfg_root = tmp_path_factory.mktemp("profile_matrix")
    cfg = cfg_root / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(built_repo))
    for profile in ("harness", "harness-apply", "all"):
        prof_app = create_app(
            registry_path=cfg,
            profile=profile,
            disabled_tools=set(),
            sessions_config={"enabled": False},
        )
        names = {t.name for t in await prof_app.list_tools()}
        assert "batho_refine_validate" in names, profile
    default_app = create_app(
        registry_path=cfg,
        profile="default",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )
    default_names = {t.name for t in await default_app.list_tools()}
    assert "batho_refine_validate" not in default_names

    gated = FastMCP("gated")
    ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=gated,
    )
    refine_validate_module.register(gated, ctx)
    assert await gated.list_tools() == []
