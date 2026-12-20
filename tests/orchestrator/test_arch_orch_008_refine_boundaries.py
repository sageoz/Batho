"""ARCH-ORCH-008: refine read path, scratch copy lock, explicit root, atomic state flip."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from batho.utils.file_io import InterProcessLock


def _built_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return alpha()\n",
        encoding="utf-8",
    )
    from batho.orchestrator.build import BuildOptions, run_build

    res = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert res.success, res.warnings
    return root


def _write_candidate(root: Path) -> Path:
    pdir = root / ".batho" / "agent" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / "gen_probe.yaml"
    path.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: gen_probe
name: Gen Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: probe-rule
    name: probe-rule
    description: probe
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/*.py"]
    actions:
      metadata:
        bsg.domain: probe
""",
        encoding="utf-8",
    )
    return path


def test_arch_orch_008_refine_bare_checkout_creates_nothing(tmp_path: Path):
    from batho.orchestrator.refine_loop import RefineLoopOptions, run_refine_trial

    root = tmp_path / "bare"
    root.mkdir()
    (root / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    result = run_refine_trial(RefineLoopOptions(root=root))
    assert not result.success
    assert not (root / ".batho").exists(), "refine read path created .batho"


def test_arch_orch_008_refine_scratch_copy_lock_contention(tmp_path: Path):
    from batho.orchestrator.refine_loop import RefineLoopOptions, run_refine_trial

    root = _built_repo(tmp_path)
    first = run_refine_trial(RefineLoopOptions(root=root))
    assert first.outcome == "no_proposal", first.message
    _write_candidate(root)

    lock_file = root / ".batho" / "batho.lock"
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
        second = run_refine_trial(RefineLoopOptions(root=root))
        assert second.outcome == "locked", second.message
        assert not second.success
        assert "lock" in second.message.lower() or "running" in second.message.lower()
        assert not (root / ".batho-scratch").exists()
    finally:
        release.set()
        holder.join(timeout=30)


def test_arch_orch_008_scratch_evaluation_does_not_mutate_active_root(
    tmp_path: Path, monkeypatch
):
    from batho.orchestrator.refine_loop import RefineLoopOptions, run_refine_trial

    root = _built_repo(tmp_path)
    first = run_refine_trial(RefineLoopOptions(root=root))
    assert first.outcome == "no_proposal", first.message
    _write_candidate(root)

    calls: list[str] = []

    def _forbid_root(root_arg=None):
        calls.append(str(root_arg))
        raise RuntimeError("set_active_root must not be called")

    import batho.core.config as config_pkg
    import batho.core.config.loader as config_loader

    monkeypatch.setattr(config_loader, "set_active_root", _forbid_root)
    monkeypatch.setattr(config_pkg, "set_active_root", _forbid_root)
    monkeypatch.setattr(
        "batho.orchestrator.plugins_apply.set_active_root", _forbid_root, raising=False
    )
    second = run_refine_trial(RefineLoopOptions(root=root))
    assert not calls, f"global active-root mutation: {calls}"
    assert second.outcome in ("accepted", "rejected", "crashed"), second.message
    assert second.outcome != "crashed", second.message


def test_arch_orch_008_set_plugin_state_preserves_header_comments(tmp_path: Path):
    from batho.orchestrator.refine_loop import _set_plugin_state

    path = tmp_path / "plugin.yaml"
    path.write_text(
        "# Header line one\n# Header line two\n"
        "schema_version: bsg-plugin.v2\nplugin_id: x\nrules: []\n",
        encoding="utf-8",
    )
    _set_plugin_state(path, "discarded", "rejected: test")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Header line one\n# Header line two\n"), text
    import yaml

    loaded = yaml.safe_load(text)
    assert loaded["state"] == "discarded"
    assert loaded["state_reason"] == "rejected: test"


def test_arch_orch_008_set_plugin_state_write_is_atomic(tmp_path: Path, monkeypatch):
    from batho.orchestrator.refine_loop import _set_plugin_state

    path = tmp_path / "plugin.yaml"
    original = "schema_version: bsg-plugin.v2\nplugin_id: x\n"
    path.write_text(original, encoding="utf-8")

    def _boom(*_a, **_k):
        raise OSError("injected atomic replace failure")

    monkeypatch.setattr(
        "batho.orchestrator.refine_loop.write_atomically", _boom, raising=False
    )
    _set_plugin_state(path, "discarded", "rejected: test")
    assert path.read_text(encoding="utf-8") == original
