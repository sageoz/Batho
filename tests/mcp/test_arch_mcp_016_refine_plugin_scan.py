"""ARCH-MCP-016: refine_report/refine_trial scan canonical plugins dir incl. *.yml."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build


def _built_repo(root: Path, *, custom_artifact: bool = False) -> Path:
    root.mkdir()
    if custom_artifact:
        (root / "batho.yaml").write_text(
            "paths:\n  artifact_dir: .state/artifact\n", encoding="utf-8"
        )
    (root / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, result.warnings
    return root


def _write_plugin(path: Path, *, state: str | None = "active") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state_line = f"state: {state}\n" if state else ""
    path.write_text(
        "schema_version: bsg-plugin.v2\n"
        "plugin_id: gen_arch_mcp_016\n"
        "name: Arch MCP 016\n"
        "version: 1.0.0\n"
        "enabled: true\n"
        f"{state_line}"
        "rules: []\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_arch_mcp_016_refine_report_includes_yml_plugin_state(
    tmp_path: Path,
) -> None:
    repo = _built_repo(tmp_path / "repo")
    _write_plugin(repo / ".batho" / "agent" / "plugins" / "gen_probe.yml", state="discarded")
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("sample", str(repo))
    app = create_app(registry_path=registry.config_path)

    res = await app.call_tool("refine_report", {"repo": "sample", "section": "fitness"})

    assert not res.is_error, res.content[0].text
    fitness = res.structured_content["sections"]["fitness"]
    assert fitness["plugin_states"].get("gen_probe.yml") == "discarded"


@pytest.mark.asyncio
async def test_arch_mcp_016_refine_report_scans_canonical_plugins_dir(
    tmp_path: Path,
) -> None:
    repo = _built_repo(tmp_path / "repo", custom_artifact=True)
    _write_plugin(repo / ".state" / "agent" / "plugins" / "gen_custom.yml", state="discarded")
    _write_plugin(
        repo / ".batho" / "agent" / "plugins" / "gen_decoy.yaml", state="active"
    )
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("sample", str(repo))
    app = create_app(registry_path=registry.config_path)

    res = await app.call_tool("refine_report", {"repo": "sample", "section": "fitness"})

    assert not res.is_error, res.content[0].text
    states = res.structured_content["sections"]["fitness"]["plugin_states"]
    assert states.get("gen_custom.yml") == "discarded"
    assert "gen_decoy.yaml" not in states


@pytest.mark.asyncio
async def test_arch_mcp_016_refine_trial_flips_yml_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.orchestrator.refine_loop import RefineTrialResult

    repo = _built_repo(tmp_path / "repo")
    plugin = repo / ".batho" / "agent" / "plugins" / "gen_trial.yml"
    _write_plugin(plugin)
    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("sample", str(repo))
    app = create_app(registry_path=registry.config_path, disabled_tools=set())

    def fake_trial(options):
        _write_plugin(plugin, state="discarded")
        return RefineTrialResult(
            success=True,
            message="rejected",
            outcome="rejected",
            attempt_id="att-1",
            reason="test rejection",
            details={"mode": "shadow"},
        )

    monkeypatch.setattr("batho.orchestrator.refine_loop.run_refine_trial", fake_trial)

    res = await app.call_tool("refine_trial", {"repo": "sample"})

    assert not res.is_error, res.content[0].text
    assert res.structured_content["flipped_files"] == ["gen_trial.yml"]
