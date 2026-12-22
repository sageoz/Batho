"""tests/integration/mcp/test_mcp_merged_refine_validate.py — behaviour-split from tests/integration/mcp/test_mcp_merged_refine_validate.py."""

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
    live = [row for row in rows if row.get("absorbed_into") is None]
    return sorted(live or rows, key=lambda row: row.get("community_id", 0))

def _v2_label_doc(repo: Path, *, name: str = "Validated Label") -> dict[str, Any]:
    rows = _live_community_rows(repo)
    assert rows, "built fixture must yield communities"
    digests = community_digest_map(rows)
    target = rows[0]["community_id"]
    return {
        "schema": V2,
        "labels": [
            {
                "community_id": target,
                "name": name,
                "member_digest": digests[target],
            }
        ],
    }

def _v2_fragment_doc(repo: Path) -> dict[str, Any]:
    rows = _live_community_rows(repo)
    assert rows, "built fixture must yield communities"
    digests = community_digest_map(rows)
    target = rows[0]["community_id"]
    return {
        "schema_version": V2,
        "labels": [
            {
                "community_id": target,
                "name": "Fragment Label",
                "member_digest": digests[target],
            }
        ],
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
    assert any(
        "selectivity" in reason
        for reason in broad["fixture_result"]["rules"][0]["reasons"]
    )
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

    fixture_gate_module = importlib.import_module("batho.modules.enrich.fixture_gate")

    def _fail_load(*_args, **_kwargs):
        raise AssertionError("fixture gate must not load in degraded mode")

    monkeypatch.setattr(fixture_gate_module, "load_gate_sample_graph", _fail_load)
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
        "labels": [
            {
                "community_id": target,
                "name": "Drifted Label",
                "member_digest": "0" * 16,
            }
        ],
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
    from tests.support.artifacts import seed_multi_artifact as _seed_multi_artifact

    repo = tmp_path / "nocomm"
    repo.mkdir()
    _seed_multi_artifact(repo)
    app = _make_app_for(repo, tmp_path)
    res = await app.call_tool(
        "batho_refine_validate",
        {
            "repo": "sample",
            "files": [
                _file("d.json", "community_decisions", json.dumps({"schema": V2}))
            ],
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
        _file(
            "b/fragment.json", "community_decisions", json.dumps(_v2_fragment_doc(repo))
        ),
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
