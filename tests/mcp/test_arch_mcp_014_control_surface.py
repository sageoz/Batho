"""ARCH-MCP-014: advertised control surface is real (verbosity + export delta/attempts)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path):
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


@pytest.mark.asyncio
async def test_arch_mcp_014_file_connectivity_detailed_differs(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    concise = await app.call_tool(
        "file_connectivity",
        {"repo": "sample", "file_path": "main.py", "response_format": "concise"},
    )
    detailed = await app.call_tool(
        "file_connectivity",
        {"repo": "sample", "file_path": "main.py", "response_format": "detailed"},
    )
    assert not concise.is_error and not detailed.is_error
    c_text = concise.content[0].text
    d_text = detailed.content[0].text
    assert c_text != d_text
    assert "max_confidence" in d_text or "confidence" in d_text


@pytest.mark.asyncio
async def test_arch_mcp_014_search_entities_detailed_differs(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    concise = await app.call_tool(
        "search_entities",
        {"repo": "sample", "query": "main", "response_format": "concise"},
    )
    detailed = await app.call_tool(
        "search_entities",
        {"repo": "sample", "query": "main", "response_format": "detailed"},
    )
    assert not concise.is_error and not detailed.is_error
    c_text = concise.content[0].text
    d_text = detailed.content[0].text
    assert c_text != d_text
    assert "signature" in d_text.lower() or "fqn" in d_text.lower()


@pytest.mark.asyncio
async def test_arch_mcp_014_export_delta_and_attempts(
    built_artifact: Path, tmp_path: Path
) -> None:
    from batho.modules.agent_layer import JOURNAL_SCHEMA, journal_path

    app = _app(tmp_path, built_artifact)
    tools = {t.name: t for t in await app.list_tools()}
    baseline_param = tools["batho_export"].parameters["properties"].get("baseline_path")
    assert baseline_param is not None

    baseline = await app.call_tool(
        "batho_export",
        {"repo": "sample", "view": "storage", "output": "baseline.json"},
    )
    assert not baseline.is_error, baseline.structured_content

    missing = await app.call_tool(
        "batho_export", {"repo": "sample", "view": "delta", "output": "delta.json"}
    )
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    assert "baseline" in missing.structured_content["message"].lower()

    delta = await app.call_tool(
        "batho_export",
        {
            "repo": "sample",
            "view": "delta",
            "baseline_path": "baseline.json",
            "output": "delta.json",
        },
    )
    assert not delta.is_error, delta.structured_content
    assert (built_artifact / "delta.json").exists()

    jpath = journal_path(built_artifact)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "schema": JOURNAL_SCHEMA,
        "op": "attempt",
        "payload": {"attempt_id": "att-1", "outcome": "accepted"},
        "applied_at": "2026-01-01T00:00:00+00:00",
        "source_file": "test",
    }
    jpath.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    attempts = await app.call_tool(
        "batho_export",
        {"repo": "sample", "view": "attempts", "output": "attempts.json"},
    )
    assert not attempts.is_error, attempts.structured_content
    out = json.loads((built_artifact / "attempts.json").read_text(encoding="utf-8"))
    assert out.get("count") == 1


@pytest.mark.asyncio
async def test_arch_mcp_014_overview_and_trace_verbosity_are_real(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    summary = await app.call_tool(
        "graph_overview", {"repo": "sample", "response_format": "summary"}
    )
    concise = await app.call_tool(
        "graph_overview", {"repo": "sample", "response_format": "concise"}
    )
    detailed = await app.call_tool(
        "graph_overview", {"repo": "sample", "response_format": "detailed"}
    )
    assert not summary.is_error and not concise.is_error and not detailed.is_error
    s_text, c_text, d_text = (
        summary.content[0].text,
        concise.content[0].text,
        detailed.content[0].text,
    )
    assert c_text != s_text and d_text != s_text
    assert "All Indexed Files" in d_text

    trace_concise = await app.call_tool(
        "trace_path",
        {
            "repo": "sample",
            "source_entity_id": "main",
            "target_entity_id": "helper",
            "response_format": "concise",
        },
    )
    trace_detailed = await app.call_tool(
        "trace_path",
        {
            "repo": "sample",
            "source_entity_id": "main",
            "target_entity_id": "helper",
            "response_format": "detailed",
        },
    )
    assert not trace_concise.is_error and not trace_detailed.is_error
    assert trace_concise.content[0].text != trace_detailed.content[0].text
    assert "signature=" in trace_detailed.content[0].text or "type=" in trace_detailed.content[0].text
