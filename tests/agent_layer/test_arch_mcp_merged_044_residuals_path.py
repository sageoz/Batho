"""ARCH-MCP-MERGED-044: residuals path derives from the canonical agent_dir()."""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import agent_dir, plugins_dir
from batho.modules.agent_layer.residuals import (
    RESIDUALS_SCHEMA,
    read_residuals,
    residuals_path,
)


def test_arch_mcp_merged_044_residuals_default_layout(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    assert agent_dir(root) == root.resolve() / ".batho" / "agent"
    assert residuals_path(root) == root.resolve() / ".batho" / "agent" / "residuals.json"
    assert plugins_dir(root) == root.resolve() / ".batho" / "agent" / "plugins"


def test_arch_mcp_merged_044_residuals_custom_artifact_layout(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "batho.yaml").write_text(
        "paths:\n  artifact_dir: .state/artifact\n", encoding="utf-8"
    )

    expected_agent = (root / ".state" / "agent").resolve()
    expected_path = expected_agent / "residuals.json"
    assert agent_dir(root) == expected_agent
    assert residuals_path(root) == expected_path

    expected_path.parent.mkdir(parents=True)
    expected_path.write_text(
        json.dumps(
            {
                "schema": RESIDUALS_SCHEMA,
                "updated_at": "2026-12-20T00:00:00Z",
                "session": "test",
                "residuals": [
                    {
                        "kind": "gap",
                        "ref": "domain_coverage",
                        "reason": "custom layout residual",
                        "ownership": "NeedsData",
                        "session": "test",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # A decoy under the default .batho/agent must not be read.
    decoy_dir = root / ".batho" / "agent"
    decoy_dir.mkdir(parents=True)
    (decoy_dir / "residuals.json").write_text("{}", encoding="utf-8")

    result = read_residuals(root)
    assert result["present"] is True
    assert result["schema"] == RESIDUALS_SCHEMA
    assert result["warnings"] == []
    assert [r["reason"] for r in result["residuals"]] == ["custom layout residual"]
