"""ARCH-MCP-028: registry RMW is inter-process locked; racing adds both land."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest


def _env() -> dict[str, str]:
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = f"{root}:{root / 'sdk'}"
    return env


def test_arch_mcp_028_two_process_add_race_keeps_both(tmp_path: Path):
    cfg = tmp_path / "mcp-repos.json"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    script = textwrap.dedent(
        """
        import sys, time
        from pathlib import Path
        from batho.mcp.registry import RepoRegistry

        class SlowLoadRegistry(RepoRegistry):
            def load(self):
                entries = super().load()
                time.sleep(0.5)
                return entries

        cfg = Path(sys.argv[1])
        name = sys.argv[2]
        ready = Path(sys.argv[3]) / f"{name}.ready"
        reg = SlowLoadRegistry(config_path=cfg)
        ready.write_text("1", encoding="utf-8")
        deadline = time.time() + 10
        while len(list(Path(sys.argv[3]).glob("*.ready"))) < 2:
            if time.time() > deadline:
                raise SystemExit("barrier timeout")
            time.sleep(0.01)
        reg.add(name=name, path=str(cfg.parent / name))
        """
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(cfg), name, str(ready_dir)],
            env=_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for name in ("repo_a", "repo_b")
    ]
    try:
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, f"child failed: {out}\n{err}"
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()

    from batho.mcp.registry import RepoRegistry

    names = {e.name for e in RepoRegistry(config_path=cfg).load()}
    assert names == {"repo_a", "repo_b"}, f"lost update: {names}"
    assert Path(str(cfg) + ".lock").exists()
