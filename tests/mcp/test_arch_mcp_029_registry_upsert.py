"""ARCH-MCP-029: registry upsert preserves stable identity and dashboard state."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from batho.mcp.registry import RepoRegistry


def test_arch_mcp_029_upsert_preserves_identity_and_state(tmp_path: Path) -> None:
    first_path = tmp_path / "repo"
    first_path.mkdir()
    (first_path / ".batho" / "artifact").mkdir(parents=True)
    reg = RepoRegistry(config_path=tmp_path / "repos.json")
    created = reg.add("sample", str(first_path))
    assert created.id

    reg.update_status("sample", "ready", last_built_at="2026-01-02T00:00:00+00:00")
    entries = reg.list_all()
    entries[0] = replace(entries[0], mode="github", branch="main")
    reg.save(entries)

    fresh_path = tmp_path / "repo-new"
    fresh_path.mkdir()
    updated = reg.add("sample", str(fresh_path), watch=True, debounce_ms=5000)

    assert updated.id == created.id
    assert updated.created_at == created.created_at
    assert updated.mode == "github"
    assert updated.branch == "main"
    assert updated.last_built_at == "2026-01-02T00:00:00+00:00"
    assert updated.path == str(fresh_path.resolve())
    assert updated.watch is True
    assert updated.debounce_ms == 5000
    persisted = reg.get("sample")
    assert persisted is not None
    assert persisted.id == created.id
    assert persisted.created_at == created.created_at
    assert persisted.mode == "github"
    assert persisted.branch == "main"
