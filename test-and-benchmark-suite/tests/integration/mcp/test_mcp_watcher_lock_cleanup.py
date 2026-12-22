"""ARCH-MCP-040: watcher repo lock slots are released on unwatch."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from batho.mcp.registry import RepoRegistry
from batho.mcp.watcher import BathoWatcherEngine
from batho.orchestrator.build import BuildOptions, run_build


def test_repo_locks_cleaned_on_repeated_watch_unwatch(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    result = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert result.success, result.warnings

    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("sample", str(repo), watch=True)
    engine = BathoWatcherEngine(registry)
    fake_result = SimpleNamespace(success=True, warnings=[])
    patch_mock = MagicMock(return_value=fake_result)

    try:
        with (
            patch("batho.orchestrator.patch.run_patch", patch_mock),
            patch("batho.mcp.tools.invalidate_reader_pool"),
        ):
            engine.start()
            for _ in range(4):
                engine._run_patch("sample", reason="manual")
                assert "sample" in engine._repo_locks
                engine.unwatch("sample")
                assert "sample" not in engine._repo_locks
                entry = registry.get("sample")
                assert entry is not None
                engine.watch(entry)
            assert engine._repo_locks == {}
    finally:
        engine.stop()
    assert engine._repo_locks == {}
