"""ARCH-MCP-030: registry load is read-only + cached; migrate() is explicit."""

from __future__ import annotations

import json
from pathlib import Path

from batho.mcp.registry import RepoRegistry


def _write_v2(path: Path) -> str:
    payload = {
        "version": 2,
        "repos": [
            {
                "name": "legacy-repo",
                "path": "/path/to/legacy",
                "watch": True,
                "debounce_ms": 3000,
                "max_file_size_kb": 500,
                "last_synced": "2026-08-01T00:00:00Z",
                "sync_state": "pending",
            }
        ],
    }
    text = json.dumps(payload)
    path.write_text(text, encoding="utf-8")
    return text


def test_load_never_writes_migration(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "mcp-repos.json"
    before = _write_v2(cfg)
    reg = RepoRegistry(config_path=cfg)

    def _forbid(*args, **kwargs):
        raise AssertionError("load() performed a write")

    monkeypatch.setattr(reg, "_save_doc", _forbid)
    entries = reg.load()
    assert len(entries) == 1
    assert cfg.read_text(encoding="utf-8") == before


def test_migrate_persists_explicitly(tmp_path: Path):
    cfg = tmp_path / "mcp-repos.json"
    _write_v2(cfg)
    reg = RepoRegistry(config_path=cfg)
    first = reg.load()[0]
    assert json.loads(cfg.read_text(encoding="utf-8"))["version"] == 2

    reg.migrate()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["version"] == 4
    assert data["repos"][0]["id"] == first.id
    second = reg.load()[0]
    assert second.id == first.id
    assert second.created_at == first.created_at


def test_load_caches_parsed_doc(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "mcp-repos.json"
    cfg.write_text(
        json.dumps(
            {
                "version": 4,
                "repos": [
                    {
                        "name": "cached",
                        "path": "/path/cached",
                        "watch": False,
                        "debounce_ms": 2000,
                        "max_file_size_kb": None,
                        "last_synced": None,
                        "sync_state": "idle",
                        "id": "a" * 32,
                        "mode": "local",
                        "branch": None,
                        "status": "not_indexed",
                        "last_built_at": None,
                        "created_at": "2026-08-01T00:00:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    reg = RepoRegistry(config_path=cfg)
    import batho.mcp.registry as reg_mod

    calls = {"n": 0}
    real_loads = json.loads

    def _counting_loads(*args, **kwargs):
        calls["n"] += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(reg_mod.json, "loads", _counting_loads)
    assert reg.load()[0].name == "cached"
    assert reg.load()[0].name == "cached"
    assert calls["n"] == 1, f"registry reparsed JSON {calls['n']} times"
