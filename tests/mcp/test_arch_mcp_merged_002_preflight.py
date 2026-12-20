"""Wave 3B: uniform missing-artifact preflight across merged tools (ARCH-MCP-MERGED-002)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.server import create_app

_EXPECTED_HINT = "Run 'batho build' first to create the artifact."

_MERGED_REQUIRING_ARTIFACT: dict[str, dict[str, Any]] = {
    "batho_overview": {},
    "batho_changes": {},
    "batho_communities": {},
    "batho_context": {"scope": {"kind": "query", "value": "x"}},
    "batho_entity": {"name": "x"},
    "batho_file": {"file_path": "x.py"},
    "batho_impact": {"scope": {"kind": "entity", "value": "x"}},
    "batho_metadata": {},
    "batho_query": {},
    "batho_refine_plan": {},
    "batho_refine_validate": {
        "files": [
            {
                "path": "decisions.json",
                "kind": "community_decisions",
                "content": (
                    '{"schema_version": "batho.community_decisions.v2", '
                    '"entries": []}'
                ),
            }
        ]
    },
    "batho_verify": {},
}


@pytest.mark.asyncio
async def test_arch_mcp_merged_002_missing_artifact_preflight_parity(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "unbuilt_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    app = create_app(
        root=str(repo),
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )

    outcomes: dict[str, tuple[str, str, str]] = {}
    for tool_name, args in _MERGED_REQUIRING_ARTIFACT.items():
        result = await app.call_tool(tool_name, args)
        assert result.is_error, f"{tool_name} must error on missing artifact"
        sc = result.structured_content
        outcomes[tool_name] = (
            sc.get("error_type", ""),
            sc.get("message", ""),
            sc.get("hint", ""),
        )

    distinct = set(outcomes.values())
    assert len(distinct) == 1, f"missing-artifact envelopes diverge: {outcomes}"
    error_type, message, hint = next(iter(distinct))
    assert error_type == "external_error"
    assert message.startswith("No Batho artifact found at ")
    assert hint == _EXPECTED_HINT


@pytest.mark.asyncio
async def test_arch_mcp_merged_002_registered_artifact_without_manifest_parity(
    tmp_path: Path,
) -> None:
    from batho.mcp.registry import RepoRegistry  # noqa: PLC0415

    repo = tmp_path / "stub_repo"
    (repo / ".batho" / "artifact").mkdir(parents=True)
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("stub", str(repo))
    app = create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )

    outcomes: dict[str, tuple[str, str, str]] = {}
    for tool_name, args in _MERGED_REQUIRING_ARTIFACT.items():
        result = await app.call_tool(tool_name, {**args, "repo": "stub"})
        assert result.is_error, f"{tool_name} must error on missing artifact"
        sc = result.structured_content
        outcomes[tool_name] = (
            sc.get("error_type", ""),
            sc.get("message", ""),
            sc.get("hint", ""),
        )
    assert len(set(outcomes.values())) == 1, outcomes
    error_type, message, hint = next(iter(outcomes.values()))
    assert error_type == "external_error"
    assert message.startswith("No Batho artifact found at ")
    assert hint == _EXPECTED_HINT
