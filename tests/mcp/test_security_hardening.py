"""Spec 01 PR-8 (task-45): security, error hygiene, and limits.

Covers:
- refine_apply.decisions_path confinement (traversal/absolute/symlink escape)
- McpLimitsConfig defaults + config wiring into metadata/source/filter caps
- central response byte cap (deterministic array truncation + response_too_large)
- clean error envelopes without tracebacks/raw exception reprs
- list/filter parameter caps
- path sanitization regression for batho_export.output / batho_load.artifact_path
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from batho.core.config.models import Config, McpLimitsConfig
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err, sanitize_error_text
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _make_export_app(tmp_path: Path, repo: Path, *, limits: Any = None) -> FastMCP:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set(),
        limits=limits if limits is not None else McpLimitsConfig(),
    )


def _structured_bytes(contract: dict[str, Any]) -> int:
    return len(json.dumps(contract, ensure_ascii=False).encode("utf-8"))


# ---------------------------------------------------------------------------
# Config model
# ---------------------------------------------------------------------------


def test_mcp_limits_config_defaults():
    limits = McpLimitsConfig()
    assert limits.max_response_bytes == 1_048_576
    assert limits.max_metadata_value_chars == 2_000
    assert limits.max_source_chars == 100_000
    assert limits.max_filter_list == 256
    cfg = Config()
    assert cfg.mcp.limits == limits


# ---------------------------------------------------------------------------
# F1: refine_apply.decisions_path confinement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    [
        "../escape.json",
        ".batho/agent/decisions/../../../../escape.json",
        "decisions.json",
    ],
)
async def test_refine_apply_rejects_decisions_path_traversal(
    tmp_path: Path, built_artifact: Path, bad_path: str
):
    app = _make_export_app(tmp_path, built_artifact, limits=McpLimitsConfig())
    res = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": bad_path,
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert sc["message"] == "decisions_path must be inside .batho/agent/decisions/"
    assert "hint" in sc and ".batho/agent/decisions/" in sc["hint"]


@pytest.mark.asyncio
async def test_refine_apply_rejects_absolute_decisions_path_outside_root(
    tmp_path: Path, built_artifact: Path
):
    app = _make_export_app(tmp_path, built_artifact)
    outside = (tmp_path / "outside-decisions.json").resolve()
    outside.write_text("{}", encoding="utf-8")
    res = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": str(outside),
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert res.is_error
    assert res.structured_content["message"] == "decisions_path must be inside .batho/agent/decisions/"
    assert res.structured_content["error_type"] == CLIENT_ERROR


@pytest.mark.asyncio
async def test_refine_apply_rejects_decisions_path_symlink_escape(
    tmp_path: Path, built_artifact: Path
):
    app = _make_export_app(tmp_path, built_artifact)
    dec_dir = built_artifact / ".batho" / "agent" / "decisions"
    dec_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-decisions.json"
    outside.write_text("{}", encoding="utf-8")
    (dec_dir / "escape-link.json").symlink_to(outside)
    res = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": ".batho/agent/decisions/escape-link.json",
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert res.is_error
    assert res.structured_content["message"] == "decisions_path must be inside .batho/agent/decisions/"
    assert res.structured_content["error_type"] == CLIENT_ERROR

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (dec_dir / "escape-dir").symlink_to(outside_dir, target_is_directory=True)
    res2 = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": ".batho/agent/decisions/escape-dir/decisions.json",
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert res2.is_error
    assert res2.structured_content["message"] == "decisions_path must be inside .batho/agent/decisions/"


@pytest.mark.asyncio
async def test_refine_apply_accepts_valid_in_root_relative_and_absolute_decisions_path(
    tmp_path: Path, built_artifact: Path
):
    app = _make_export_app(tmp_path, built_artifact)
    dec_dir = built_artifact / ".batho" / "agent" / "decisions"
    dec_dir.mkdir(parents=True, exist_ok=True)

    rel = ".batho/agent/decisions/custom.json"
    res = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": rel,
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert not res.is_error, res.structured_content
    assert res.structured_content["communities"]["decisions_path"] == str((dec_dir / "custom.json").resolve())

    abs_target = (dec_dir / "custom_abs.json").resolve()
    res2 = await app.call_tool(
        "refine_apply",
        {
            "repo": "sample",
            "decisions_path": str(abs_target),
            "skip_plugins": True,
            "dry_run": True,
        },
    )
    assert not res2.is_error, res2.structured_content
    assert res2.structured_content["communities"]["decisions_path"] == str(abs_target)


@pytest.mark.asyncio
async def test_refine_apply_default_decisions_path_unchanged(
    tmp_path: Path, built_artifact: Path
):
    app = _make_export_app(tmp_path, built_artifact)
    res = await app.call_tool(
        "refine_apply", {"repo": "sample", "skip_plugins": True, "dry_run": True}
    )
    assert not res.is_error, res.structured_content
    from batho.modules.agent_layer import decisions_dir

    expected = decisions_dir(built_artifact.resolve()) / "decisions.json"
    assert res.structured_content["communities"]["decisions_path"] == str(expected)


# ---------------------------------------------------------------------------
# F2/F4: limits wiring (config path + explicit limits)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_limits_loaded_from_batho_yaml_config(tmp_path: Path, built_artifact: Path):
    from batho.core.config import reload_config

    (built_artifact / "batho.yaml").write_text(
        "mcp:\n"
        "  limits:\n"
        "    max_filter_list: 2\n"
        "    max_response_bytes: 4096\n"
        "    max_metadata_value_chars: 1\n"
        "    max_source_chars: 3\n",
        encoding="utf-8",
    )
    reload_config()
    app = create_app(root=str(built_artifact), disabled_tools=set())

    # max_filter_list from config
    res = await app.call_tool(
        "graph_query", {"entity_types": ["FUNCTION", "CLASS", "METHOD"]}
    )
    assert res.is_error
    assert res.structured_content["error_type"] == CLIENT_ERROR
    assert "entity_types" in res.structured_content["message"]
    assert "2" in res.structured_content["message"]

    # max_metadata_value_chars from config: string values > 1 are truncated+wrapped
    res2 = await app.call_tool(
        "graph_query", {"include_metadata": True, "limit": 50}
    )
    assert not res2.is_error
    nodes = res2.structured_content["graph"]["nodes"]
    any_truncated = any(node.get("metadata_truncated") for node in nodes)
    assert any_truncated


@pytest.mark.asyncio
async def test_explicit_limits_cap_source_chars(tmp_path: Path, built_artifact: Path):
    app = _make_export_app(
        tmp_path, built_artifact, limits={"max_source_chars": 3}
    )
    res = await app.call_tool(
        "get_entity",
        {"repo": "sample", "entity_id": "main", "include_source": True, "max_source_chars": 50},
    )
    assert not res.is_error, res.structured_content
    node = res.structured_content["graph"]["nodes"][0]
    source = node.get("source")
    assert source is not None
    assert source["truncated"] is True
    assert len(source["raw_content"]) <= 3
    assert source["original_chars"] > 3


@pytest.mark.asyncio
async def test_explicit_limits_metadata_value_cap(tmp_path: Path, built_artifact: Path):
    app = _make_export_app(
        tmp_path, built_artifact, limits={"max_metadata_value_chars": 1}
    )
    res = await app.call_tool(
        "graph_query", {"include_metadata": True, "limit": 50}
    )
    assert not res.is_error, res.structured_content
    nodes = res.structured_content["graph"]["nodes"]
    assert any(node.get("metadata_truncated") for node in nodes)


@pytest.mark.asyncio
async def test_explicit_limits_list_cap_names_param_and_cap(tmp_path: Path, built_artifact: Path):
    app = _make_export_app(tmp_path, built_artifact, limits={"max_filter_list": 2})
    res = await app.call_tool(
        "graph_query", {"entity_types": ["FUNCTION", "CLASS", "METHOD"]}
    )
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert "entity_types" in sc["message"]
    assert "2" in sc["message"]
    assert "max_filter_list" in sc.get("hint", "")

    ok = await app.call_tool(
        "graph_query", {"entity_types": ["FUNCTION", "CLASS"], "limit": 1}
    )
    assert not ok.is_error, ok.structured_content


# ---------------------------------------------------------------------------
# F4: default list caps across parameters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "param", "value"),
    [
        ("graph_query", "entity_types", ["FUNCTION"] * 257),
        ("graph_query", "entity_categories", ["code"] * 257),
        ("graph_query", "relation_types", ["CALLS"] * 257),
        ("graph_query", "symbol_roles", ["ReadAccess"] * 257),
        ("graph_query", "metadata_filters", [{"key": "bsg.category", "op": "exists"}] * 257),
        ("graph_query", "fields", ["name"] * 257),
        ("graph_query", "metadata_keys", ["bsg.category"] * 257),
        ("search_entities", "entity_types", ["FUNCTION"] * 257),
        ("trace_path", "relation_types", ["CALLS"] * 257),
        ("profile_entities", "entity_types", ["FUNCTION"] * 257),
        ("read_artifact_table", "columns", ["entity_id"] * 257),
        ("get_communities", "community_ids", list(range(257))),
    ],
)
async def test_list_params_over_default_cap_rejected(
    tmp_path: Path,
    built_artifact: Path,
    tool_name: str,
    param: str,
    value: list[Any],
):
    app = _make_export_app(tmp_path, built_artifact)
    args: dict[str, Any] = {param: value}
    if tool_name not in ("read_artifact_table", "get_communities", "list_repos"):
        args.setdefault("repo", "sample")
    res = await app.call_tool(tool_name, args)
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert param in sc["message"]
    assert "256" in sc["message"]


# ---------------------------------------------------------------------------
# F3: central response byte cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_cap_truncates_graph_query_deterministically(
    tmp_path: Path, built_artifact: Path
):
    baseline_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": 10_000_000}
    )
    baseline = await baseline_app.call_tool("graph_query", {"limit": 50})
    assert not baseline.is_error
    base_sc = baseline.structured_content
    base_nodes = len(base_sc["graph"]["nodes"])
    base_size = _structured_bytes(base_sc)
    assert base_nodes > 0
    cap = max(600, base_size // 2)

    capped_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": cap}
    )
    res = await capped_app.call_tool("graph_query", {"limit": 50})
    assert not res.is_error, res.structured_content
    sc = res.structured_content
    assert _structured_bytes(sc) <= cap
    assert len(sc["graph"]["nodes"]) < base_nodes
    assert len(sc["graph"]["nodes"]) > 0
    meta = sc["meta"]
    assert meta["response_truncated"] is True
    assert meta["pagination"]["truncated"] is True
    assert meta["pagination"]["offset"] == 0
    assert meta["pagination"]["next_offset"] == len(sc["graph"]["nodes"])
    assert meta["returned_nodes"] == len(sc["graph"]["nodes"])
    text = res.content[0].text
    assert "response_truncated=true" in text
    assert "max_response_bytes" in text

    # Deterministic: identical call yields byte-identical payload/text.
    res2 = await capped_app.call_tool("graph_query", {"limit": 50})
    assert res2.structured_content == sc
    assert res2.content[0].text == text


@pytest.mark.asyncio
async def test_response_cap_pagination_respects_offset(tmp_path: Path, built_artifact: Path):
    baseline_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": 10_000_000}
    )
    baseline = await baseline_app.call_tool("graph_query", {"limit": 50, "offset": 2})
    base_size = _structured_bytes(baseline.structured_content)
    cap = max(600, base_size // 2)
    capped_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": cap}
    )
    res = await capped_app.call_tool("graph_query", {"limit": 50, "offset": 2})
    assert not res.is_error, res.structured_content
    sc = res.structured_content
    meta = sc["meta"]
    assert meta["response_truncated"] is True
    assert meta["pagination"]["offset"] == 2
    assert meta["pagination"]["next_offset"] == 2 + len(sc["graph"]["nodes"])


@pytest.mark.asyncio
async def test_response_cap_truncates_other_list_tools(tmp_path: Path, built_artifact: Path):
    baseline_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": 10_000_000}
    )
    baseline = await baseline_app.call_tool(
        "read_artifact_table",
        {"repo": "sample", "table": "agent_views", "limit": 100},
    )
    assert not baseline.is_error, baseline.structured_content
    base_rows = len(baseline.structured_content["rows"])
    base_size = _structured_bytes(baseline.structured_content)
    cap = max(700, base_size // 2)

    capped_app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": cap}
    )
    res = await capped_app.call_tool(
        "read_artifact_table",
        {"repo": "sample", "table": "agent_views", "limit": 100},
    )
    assert not res.is_error, res.structured_content
    sc = res.structured_content
    assert _structured_bytes(sc) <= cap
    assert len(sc["rows"]) < base_rows
    assert sc["meta"]["response_truncated"] is True
    assert sc["meta"]["pagination"]["truncated"] is True
    assert sc["meta"]["pagination"]["next_offset"] == len(sc["rows"])


@pytest.mark.asyncio
async def test_response_cap_non_list_payload_returns_response_too_large(
    tmp_path: Path, built_artifact: Path, monkeypatch: pytest.MonkeyPatch
):
    from batho.mcp.tools_impl import diagnostics_tools

    monkeypatch.setattr(
        diagnostics_tools,
        "status_server_status",
        lambda *_a, **_k: {"blob": "x" * 20_000},
    )
    app = _make_export_app(
        tmp_path, built_artifact, limits={"max_response_bytes": 500}
    )
    res = await app.call_tool("batho_status", {"repo": "sample"})
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert "response_too_large" in sc["message"]
    assert sc.get("hint")
    assert sc["details"]["error_code"] == "response_too_large"
    assert sc["details"]["max_response_bytes"] == 500


# ---------------------------------------------------------------------------
# F3: error hygiene
# ---------------------------------------------------------------------------


def test_err_sanitizes_traceback_and_raw_exception_repr():
    dirty = (
        "Patch failed\n"
        "Traceback (most recent call last):\n"
        '  File "/secret/project/x.py", line 42, in run\n'
        "    raise ValueError('raw boom')\n"
        "ValueError('raw boom')"
    )
    cleaned = sanitize_error_text(dirty)
    assert "Traceback (most recent call last)" not in cleaned
    assert 'File "' not in cleaned
    assert "ValueError(" not in cleaned
    result = err(dirty, hint='see File "/x.py", line 1')
    text = result.content[0].text
    assert "Traceback (most recent call last)" not in text
    assert 'File "' not in text
    assert "ValueError(" not in text


@pytest.mark.asyncio
async def test_internal_exception_returns_clean_server_error_envelope(
    tmp_path: Path, built_artifact: Path, monkeypatch: pytest.MonkeyPatch
):
    from batho.mcp._support import McpAppContext

    def _boom(*_a, **_k):
        raise RuntimeError(
            "secret-internal-boom\n"
            "Traceback (most recent call last):\n"
            '  File "/tmp/secret.py", line 9, in f\n'
            "ValueError('raw secret')"
        )

    monkeypatch.setattr(McpAppContext, "resolve_repo", _boom)
    app = _make_export_app(tmp_path, built_artifact)
    res = await app.call_tool("graph_query", {"repo": "sample"})
    assert res.is_error
    sc = res.structured_content
    assert sc["error"] is True
    assert sc["error_type"] == "server_error"
    assert sc["retryable"] is False
    assert "hint" in sc
    text = "\n".join(getattr(block, "text", "") for block in res.content)
    combined = text + "\n" + sc["message"]
    assert "Traceback (most recent call last)" not in combined
    assert 'File "' not in combined
    assert "secret-internal-boom" not in combined
    assert "ValueError(" not in combined


@pytest.mark.asyncio
async def test_tool_error_path_sanitized_by_boundary(
    tmp_path: Path, built_artifact: Path, monkeypatch: pytest.MonkeyPatch
):
    from batho.mcp.tools_impl import query_tools

    def _dirty(*_a, **_k):
        raise ValueError(
            'bad filter\nTraceback (most recent call last):\n'
            '  File "/tmp/a.py", line 1\nMetadataFilterError("raw")'
        )

    monkeypatch.setattr(query_tools, "validate_metadata_filters", _dirty)
    app = _make_export_app(tmp_path, built_artifact)
    res = await app.call_tool(
        "graph_query",
        {"repo": "sample", "metadata_filters": [{"key": "bsg.category", "op": "exists"}]},
    )
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert sc["retryable"] is False
    text = "\n".join(getattr(block, "text", "") for block in res.content)
    combined = text + "\n" + sc["message"]
    assert "Traceback (most recent call last)" not in combined
    assert 'File "' not in combined
    assert "MetadataFilterError(" not in combined
    assert '"raw"' not in combined


@pytest.mark.asyncio
async def test_missing_artifact_maps_to_external_error(tmp_path: Path):
    repo = tmp_path / "no_artifact_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def x(): pass\n", encoding="utf-8")
    app = create_app(
        root=str(repo), disabled_tools=set(), limits=McpLimitsConfig()
    )
    res = await app.call_tool("graph_overview", {})
    assert res.is_error
    sc = res.structured_content
    assert sc["error_type"] == EXTERNAL_ERROR
    assert sc["error"] is True
    assert sc["retryable"] is False


# ---------------------------------------------------------------------------
# F5: path sanitization regressions (batho_export / batho_load)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batho_export_path_sanitization(tmp_path: Path, built_artifact: Path):
    app = _make_export_app(tmp_path, built_artifact)

    # traversal
    res = await app.call_tool(
        "batho_export", {"repo": "sample", "output": "../escape.json"}
    )
    assert res.is_error
    assert "Output path rejected" in res.structured_content["message"]
    assert res.structured_content["error_type"] == CLIENT_ERROR

    # absolute outside
    outside = (tmp_path / "outside-export.json").resolve()
    res_abs = await app.call_tool(
        "batho_export", {"repo": "sample", "output": str(outside)}
    )
    assert res_abs.is_error
    assert "Output path rejected" in res_abs.structured_content["message"]

    # symlink escape through an in-root directory
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (built_artifact / "linkdir").symlink_to(outside_dir, target_is_directory=True)
    res_link = await app.call_tool(
        "batho_export", {"repo": "sample", "output": "linkdir/escape.json"}
    )
    assert res_link.is_error
    assert "Output path rejected" in res_link.structured_content["message"]
    assert not (outside_dir / "escape.json").exists()

    # valid relative path still works
    ok = await app.call_tool(
        "batho_export", {"repo": "sample", "output": "export_ok.json"}
    )
    assert not ok.is_error, ok.structured_content
    assert (built_artifact / "export_ok.json").exists()


@pytest.mark.asyncio
async def test_batho_load_path_sanitization(tmp_path: Path, built_artifact: Path):
    from batho.orchestrator.export import run_export, ExportOptions

    target = tmp_path / "target_repo"
    target.mkdir()
    (target / "main.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    zip_path = target / "artifact.zip"
    exp = run_export(ExportOptions(root=built_artifact, pack=True, output=zip_path))
    assert exp.success, getattr(exp, "warnings", exp)
    assert zip_path.exists()

    app = _make_export_app(tmp_path, target)

    # traversal
    res = await app.call_tool(
        "batho_load", {"repo": "sample", "artifact_path": "../artifact.zip"}
    )
    assert res.is_error
    assert "Artifact path rejected" in res.structured_content["message"]
    assert res.structured_content["error_type"] == CLIENT_ERROR

    # absolute outside
    res_abs = await app.call_tool(
        "batho_load", {"repo": "sample", "artifact_path": str(zip_path.resolve())}
    )
    assert res_abs.is_error
    assert "Artifact path rejected" in res_abs.structured_content["message"]

    # symlink escape
    outside_zip = tmp_path / "outside.zip"
    outside_zip.write_bytes(zip_path.read_bytes())
    (target / "link.zip").symlink_to(outside_zip)
    res_link = await app.call_tool(
        "batho_load", {"repo": "sample", "artifact_path": "link.zip"}
    )
    assert res_link.is_error
    assert "Artifact path rejected" in res_link.structured_content["message"]

    # valid relative path accepted
    ok = await app.call_tool(
        "batho_load", {"repo": "sample", "artifact_path": "artifact.zip", "force": True}
    )
    assert not ok.is_error, ok.structured_content
