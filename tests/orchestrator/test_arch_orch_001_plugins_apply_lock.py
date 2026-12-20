"""ARCH-ORCH-001: plugins apply uses the repo lock and rolls back failed runs."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.utils.file_io import InterProcessLock


def _seed_artifact(root: Path, run_uuid: str = "r1") -> BathoBundle:
    db = BathoBundle(root)
    internal = db.create_run(run_uuid, root_path=str(root))
    db.upsert_file_tracking([{
        "file_path": "app/x.py",
        "content_hash": "hash_x",
        "mtime_ns": 1,
        "inode": None,
        "size": 50,
        "is_indexed": True,
        "last_run_uuid": run_uuid,
    }])
    writer = db._writers[internal]
    writer.write_file_artifact(
        1,
        agent={"entities": [{
            "id": f"{root}/app/x.py::foo",
            "name": "foo",
            "type": "FUNCTION",
            "file": str(root / "app/x.py"),
            "start_line": 1,
            "end_line": 3,
            "signature": "def foo():",
            "is_exported": True,
            "fqn": "x.foo",
            "metadata": {},
        }]},
        storage={"entities": [{
            "id": f"{root}/app/x.py::foo",
            "raw_content": "def foo():\n    pass\n",
            "syntax_glue": {"leading_whitespace": "", "trailing_whitespace": ""},
            "ast_node_type": "function_definition",
            "start_byte": 0,
            "end_byte": 21,
        }]},
        rels=[],
        content_hash="hash_x",
    )
    db.complete_run(run_uuid, entity_count=1, file_count=1)
    return db


def _write_plugin(root: Path) -> Path:
    pdir = root / ".batho" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    plugin = pdir / "quarantine.yaml"
    plugin.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: quarantine_p
name: Quarantine P
version: 1.0.0
enabled: true
rules:
  - rule_id: quarantine-all
    name: quarantine-all
    description: quarantine all entities
    severity: warning
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.noise: true
        bsg.quarantined: true
""",
        encoding="utf-8",
    )
    (root / "batho.yaml").write_text(
        "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
        "  builtin_plugins: []\n  custom_rules_dir: .batho/plugins\n",
        encoding="utf-8",
    )
    return plugin


def test_arch_orch_001_plugins_apply_refuses_when_lock_held(tmp_path: Path):
    from batho.core.config.loader import reload_config
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    before_run = BathoBundle(tmp_path).get_latest_run_id()
    lock_file = tmp_path / ".batho" / "batho.lock"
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
        result = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
        assert not result.success, "plugins apply succeeded despite held lock"
        assert "lock" in result.message.lower() or "running" in result.message.lower()
        assert BathoBundle(tmp_path).get_latest_run_id() == before_run
    finally:
        release.set()
        holder.join(timeout=30)
        reload_config()


def test_arch_orch_001_plugins_apply_marks_run_failed_on_write_error(
    tmp_path: Path, monkeypatch
):
    from batho.core.config.loader import reload_config
    from batho.modules.storage.arrow_bundle.writer import BathoBundleWriter
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()

    def _boom(self, *args, **kwargs):
        raise RuntimeError("injected mid-write failure")

    monkeypatch.setattr(BathoBundleWriter, "write_file_artifact", _boom)
    with pytest.raises(RuntimeError, match="injected mid-write failure"):
        run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    db = BathoBundle(tmp_path)
    run_uuid = db.get_latest_run_id()
    assert run_uuid and run_uuid.startswith("plugins_apply_")
    run = db.get_run(run_uuid)
    assert run is not None and run["status"] == "failed", run
    reload_config()

def test_arch_orch_001_plugins_apply_dry_run_skips_lock(tmp_path: Path):
    from batho.core.config.loader import reload_config
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _seed_artifact(tmp_path)
    _write_plugin(tmp_path)
    reload_config()
    lock_file = tmp_path / ".batho" / "batho.lock"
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
        result = run_plugins_apply(PluginsApplyOptions(root=tmp_path, dry_run=True))
        assert result.dry_run
        assert result.success, result.message
        assert "lock" not in result.message.lower()
    finally:
        release.set()
        holder.join(timeout=30)
        reload_config()
