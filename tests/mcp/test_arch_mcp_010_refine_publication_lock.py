"""ARCH-MCP-010: live refine_apply holds the repository mutation lock across stages."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build
from batho.utils.file_io import InterProcessLock

PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_lock_probe
name: Lock Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: lock-probe
    name: lock-probe
    description: probe
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ['ghost_caller.py']
    actions:
      metadata:
        bsg.domain: lockprobe
"""


def test_arch_mcp_010_refine_apply_refuses_when_lock_held(tmp_path: Path):
    import asyncio

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / "ghost_caller.py").write_text(
        "import somemissingpkg\n\n\ndef call_ghost():\n    somemissingpkg.do()\n",
        encoding="utf-8",
    )
    res = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert res.success, res.warnings
    pdir = repo / ".batho" / "agent" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "gen_lock_probe.yaml").write_text(PLUGIN, encoding="utf-8")

    config_path = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=config_path).add("sample", str(repo))
    app = create_app(registry_path=config_path, disabled_tools=set())

    from batho.modules.storage.arrow_bundle.bundle import BathoBundle

    before_run = BathoBundle(repo).get_latest_run_id()
    lock_file = repo / ".batho" / "batho.lock"
    ready = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        with InterProcessLock(lock_file):
            ready.set()
            release.wait(timeout=30)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    try:
        assert ready.wait(timeout=30)
        tool_res = asyncio.run(
            app.call_tool("refine_apply", {"repo": "sample"})
        )
        assert tool_res.is_error, "refine_apply succeeded despite held lock"
        text = (tool_res.content[0].text or "").lower()
        assert "lock" in text or "already running" in text, text
        assert BathoBundle(repo).get_latest_run_id() == before_run
    finally:
        release.set()
        holder.join(timeout=30)
