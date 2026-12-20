"""Tests for the artifact-aware default-repo ladder (SPEC_MCP_DEFAULT_REPO).

Covers DT-1..DT-11: the DR-1 resolution ladder on RepoRegistry, the shared
decision helper in tools.py, teaching errors, sticky-default lifecycle, v4
schema migration, and the set_default_repo tool.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import FastMCP

from batho.mcp.registry import RepoRegistry, RepoEntry
from batho.mcp.server import create_app
from batho.mcp._support import resolve_repo_target as _resolve_repo_target, resolve_root_path as _resolve_root_path
from batho.orchestrator.build import run_build, BuildOptions


@pytest.fixture
def registry_path(tmp_path: Path) -> Path:
    return tmp_path / "mcp-repos.json"


def _make_repo(root: Path, name: str, *, artifact: bool = True) -> Path:
    """Create a repo dir; optionally stub a .batho/artifact dir (filesystem truth)."""
    repo = root / name
    repo.mkdir(parents=True)
    if artifact:
        (repo / ".batho" / "artifact").mkdir(parents=True)
    return repo


def _register(reg: RepoRegistry, root: Path, names: list[str], artifacts: dict[str, bool] | None = None) -> None:
    artifacts = artifacts or {}
    for name in names:
        path = _make_repo(root, name, artifact=artifacts.get(name, True))
        reg.add(name, str(path))


# --- DT-1: the live bug — artifact-less first entry must be skipped ---------

def test_dt1_default_skips_artifact_less_first_entry(registry_path: Path, tmp_path: Path):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["testrepo", "batho"], artifacts={"testrepo": False})
    entry, via = reg.resolve_default()
    assert entry is not None and entry.name == "batho"
    assert via == "sole_artifact"


# --- DT-2: sole-artifact repo selected regardless of position ---------------

@pytest.mark.parametrize("position", [0, 1, 2])
def test_dt2_sole_artifact_any_position(registry_path: Path, tmp_path: Path, position: int):
    reg = RepoRegistry(config_path=registry_path)
    names = ["a", "b", "c"]
    artifacts = {name: False for name in names}
    artifacts[names[position]] = True
    _register(reg, tmp_path, names, artifacts)
    entry, via = reg.resolve_default()
    assert entry is not None and entry.name == names[position]
    assert via == "sole_artifact"


# --- DT-3: sticky wins over recency; artifact-less sticky falls through -----

def test_dt3_sticky_beats_recency_and_falls_through_when_artifact_gone(
    registry_path: Path, tmp_path: Path
):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["old", "fresh"])
    # Make "fresh" the most recently built.
    reg.update_status("fresh", "ready", last_built_at="2026-12-16T10:00:00+00:00")
    reg.update_status("old", "ready", last_built_at="2026-12-01T10:00:00+00:00")

    entry, via = reg.resolve_default()
    assert (entry.name, via) == ("fresh", "most_recent")

    reg.set_default("old")
    entry, via = reg.resolve_default()
    assert (entry.name, via) == ("old", "sticky")

    # Sticky target's artifact disappears → ladder falls through (DR-1 L1 gate).
    import shutil
    shutil.rmtree(tmp_path / "old" / ".batho")
    entry, via = reg.resolve_default()
    # Only "fresh" has an artifact now → sole_artifact label, same repo.
    assert (entry.name, via) == ("fresh", "sole_artifact")


# --- DT-4: deterministic tie-breaks (golden) --------------------------------

def test_dt4_deterministic_tie_breaks(registry_path: Path, tmp_path: Path):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["zulu", "alpha", "mike"])
    reg.update_status("zulu", "ready", last_built_at="2026-12-10T00:00:00+00:00")
    reg.update_status("alpha", "ready", last_built_at="2026-12-15T00:00:00+00:00")
    reg.update_status("mike", "ready", last_built_at="2026-12-15T00:00:00+00:00")

    # Run 1 and run 2 must agree byte-for-byte on the decision.
    first = reg.resolve_default()
    second = reg.resolve_default()
    assert first == second
    # alpha and mike tie on last_built_at → name asc picks alpha.
    entry, via = reg.resolve_default()
    assert (entry.name, via) == ("alpha", "most_recent")

    # last_synced breaks a last_built_at tie.
    reg.update_sync_state("mike", "idle", last_synced="2026-12-16T00:00:00+00:00")
    entry, _ = reg.resolve_default()
    assert entry.name == "mike"


# --- DT-5: zero artifact repos → teaching error listing repos + fixes -------

def test_dt5_teaching_error_when_no_artifacts(registry_path: Path, tmp_path: Path):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["testrepo", "other"], artifacts={"testrepo": False, "other": False})
    with pytest.raises(ValueError) as excinfo:
        _resolve_repo_target(None, reg, None)
    message = str(excinfo.value)
    assert "no registered repo has a Batho artifact" in message
    assert "testrepo" in message and "artifact: MISSING" in message
    assert "other" in message and "artifact: MISSING" in message
    assert 'pass repo=' in message
    assert "set_default_repo" in message
    assert "batho build" in message


# --- DT-6: removing the sticky default clears it and re-resolves ------------

def test_dt6_remove_default_repo_clears_sticky(registry_path: Path, tmp_path: Path):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["one", "two"])
    reg.set_default("one")
    assert reg.default_name() == "one"
    assert reg.remove("one") is True
    assert reg.default_name() is None
    entry, via = reg.resolve_default()
    assert entry is not None and entry.name == "two"


# --- DT-7: v3 migration + unknown default degrades to None ------------------

def test_dt7_v3_migration_and_unknown_default(registry_path: Path, tmp_path: Path):
    repo = _make_repo(tmp_path, "legacy", artifact=True)
    v3_doc = {
        "version": 3,
        "repos": [{
            "name": "legacy", "path": str(repo), "watch": False,
            "debounce_ms": 2000, "sync_state": "idle", "watch_mode": "auto",
            "id": "abc123", "created_at": "2026-01-01T00:00:00+00:00",
            "status": "ready",
        }],
    }
    registry_path.write_text(json.dumps(v3_doc), encoding="utf-8")
    reg = RepoRegistry(config_path=registry_path)
    entries = reg.load()
    assert [e.name for e in entries] == ["legacy"]
    assert reg.default_name() is None

    # v4 round-trip preserves the sticky default.
    reg.set_default("legacy")
    doc = json.loads(registry_path.read_text(encoding="utf-8"))
    assert doc["version"] == 4 and doc["default"] == "legacy"

    # Unknown default name → None + warning, load still succeeds.
    doc["default"] = "ghost"
    registry_path.write_text(json.dumps(doc), encoding="utf-8")
    reg2 = RepoRegistry(config_path=registry_path)
    assert reg2.default_name() is None
    assert [e.name for e in reg2.load()] == ["legacy"]


# --- DT-8: _resolve_repo_target and _resolve_root_path agree ----------------

def test_dt8_decision_and_root_path_parity(registry_path: Path, tmp_path: Path):
    reg = RepoRegistry(config_path=registry_path)
    _register(reg, tmp_path, ["first", "second"], artifacts={"first": False})

    # Explicit branch.
    assert _resolve_repo_target("second", reg, None) == ("second", "explicit")
    assert _resolve_root_path("second", None, reg) == str((tmp_path / "second").resolve())

    # Ladder branch (repo=None → sole artifact repo).
    name, via = _resolve_repo_target(None, reg, None)
    assert (name, via) == ("second", "sole_artifact")
    assert _resolve_root_path(None, None, reg) == str((tmp_path / "second").resolve())

    # Root-fallback branch (no artifact repos, --root set).
    empty_reg = RepoRegistry(config_path=registry_path.parent / "empty.json")
    _register(empty_reg, tmp_path, ["bare"], artifacts={"bare": False})
    root = str((tmp_path / "anywhere").resolve())
    name, via = _resolve_repo_target(None, empty_reg, root)
    assert (name, via) == (root, "root_fallback")
    assert _resolve_root_path(None, root, empty_reg) == root

    # Unknown explicit repo rejected on both paths.
    with pytest.raises(ValueError, match="is not registered"):
        _resolve_repo_target("ghost", reg, None)
    with pytest.raises(ValueError, match="is not registered"):
        _resolve_root_path("ghost", None, reg)


# --- DT-9: contract — honest tool descriptions ------------------------------

def test_dt9_tool_descriptions_ladder_contract():
    import batho.mcp.tools as tools_module
    mcp_dir = Path(tools_module.__file__).parent
    paths = [mcp_dir / "tools.py", *sorted((mcp_dir / "tools_impl").glob("*.py"))]
    source = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    assert "first registered" not in source
    assert source.count("artifact-aware ladder") >= 10
    assert "set_default_repo" in source


# --- DT-10: one poisoned entry never breaks resolution of the others --------

def test_dt10_poisoned_entry_isolated(registry_path: Path, tmp_path: Path):
    good = _make_repo(tmp_path, "good", artifact=True)
    doc = {
        "version": 4,
        "default": None,
        "repos": [
            {"name": "bad", "path": str(tmp_path / "nonexistent"), "debounce_ms": "not-a-number",
             "sync_state": "bogus", "watch_mode": "bogus", "id": "", "created_at": ""},
            {"name": "good", "path": str(good), "watch": False, "debounce_ms": 2000,
             "sync_state": "idle", "watch_mode": "auto", "id": "x" * 32,
             "created_at": "2026-01-01T00:00:00+00:00", "status": "ready"},
        ],
    }
    registry_path.write_text(json.dumps(doc), encoding="utf-8")
    reg = RepoRegistry(config_path=registry_path)
    entries = reg.load()
    assert [e.name for e in entries] == ["bad", "good"]  # poisoned entry still loads
    entry, via = reg.resolve_default()
    assert entry is not None and entry.name == "good"  # resolution unaffected


# --- DT-11: set_default_repo tool (app-level) -------------------------------

@pytest.fixture
def repo_with_artifact(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main(): pass\n", encoding="utf-8")
    run_build(BuildOptions(root=repo))
    return repo


@pytest.fixture
def mcp_app(tmp_path: Path) -> FastMCP:
    return create_app(registry_path=tmp_path / "mcp-repos.json")


@pytest.mark.asyncio
async def test_dt11_set_default_repo_tool(mcp_app: FastMCP, repo_with_artifact: Path, tmp_path: Path):
    # Unknown name → teaching error.
    res = await mcp_app.call_tool("set_default_repo", {"name": "ghost"})
    assert res.is_error
    assert "not found in registry" in res.content[0].text

    # Register one repo, pin it, re-pin (idempotent).
    await mcp_app.call_tool("add_repo", {"name": "sample", "path": str(repo_with_artifact)})
    res = await mcp_app.call_tool("set_default_repo", {"name": "sample"})
    assert not res.is_error
    assert res.structured_content["sticky_default"] == "sample"
    assert res.structured_content["has_artifact"] is True
    assert res.structured_content["resolved_via"] == "sticky"
    res2 = await mcp_app.call_tool("set_default_repo", {"name": "sample"})
    assert res2.structured_content["sticky_default"] == "sample"

    # list_repos surfaces the default marker + sticky state (DR-6).
    res = await mcp_app.call_tool("list_repos", {})
    assert res.structured_content["sticky_default"] == "sample"
    assert res.structured_content["resolved_via"] == "sticky"
    marked = [r for r in res.structured_content["repos"] if r["name"] == "sample"]
    assert marked and marked[0]["default"] is True

    # remove_repo clears the sticky default (DR-8) — registry-level check
    # (list_repos now takes its empty-registry error path).
    await mcp_app.call_tool("remove_repo", {"name": "sample"})
    res = await mcp_app.call_tool("list_repos", {})
    assert res.is_error  # no repos registered anymore
    doc = json.loads((tmp_path / "mcp-repos.json").read_text(encoding="utf-8"))
    assert doc["default"] is None
