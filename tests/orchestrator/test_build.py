"""Integration and edge case tests for Batho's build orchestrator.

This module validates that the build pipeline:
1. Rejects execution and yields warning results if another process holds the build lock.
2. Cleans up files and marks the run as failed in the Arrow Bundle when the build encounters a hard error.
3. Issues warnings when case-insensitive filename collisions are detected on case-insensitive filesystems.
4. Marks oversized files as opaque snapshots and logs warnings without failing the entire build.
"""

from __future__ import annotations

import threading

import pytest
from pathlib import Path
from unittest.mock import patch

from batho.orchestrator.build import run_build, BuildOptions
from batho.utils.file_io import InterProcessLock
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def test_build_lock_conflict(tmp_path: Path):
    """Verify that run_build returns a failure result when lock cannot be acquired.

    Scenario:
        A build is already running or another process has left a lock active.
        When `run_build` attempts to start, it should fail immediately rather than proceeding
        and corrupting the database or writing partial assets.

    Execution Flow:
        1. Initialize repo structure and mock `.batho/batho.lock`.
        2. Acquire lock externally using `InterProcessLock`.
        3. Invoke `run_build` with `BuildOptions` pointing to the repository root.
        4. Assert that `res.success` is False.
        5. Verify that appropriate "lock" or "Another Batho process" warning is logged.

    Expectations:
        - Build gracefully exits with success=False.
        - Proper diagnostics are recorded in the build result warnings.
    """
    # Setup dummy directory
    root = tmp_path / "repo"
    root.mkdir()
    
    lock_file = root / ".batho" / "batho.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    
    # Hold the lock externally in another thread (same-thread reentry is allowed)
    ready = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        with InterProcessLock(lock_file):
            ready.set()
            release.wait(timeout=30)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    try:
        assert ready.wait(timeout=30)
        options = BuildOptions(root=root)
        res = run_build(options)
        assert res.success is False
        assert any(
            "Another Batho process" in w or "failed" in w.lower() or "lock" in w.lower()
            for w in res.warnings
        )
    finally:
        release.set()
        holder.join(timeout=30)


def test_build_failed_cleanup(tmp_path: Path):
    """Verify that on build failure, db.fail_run is called and store.cleanup_streams is called.

    Scenario:
        The build process encounters an unexpected failure midway through indexing the codebase.
        The system must catch the error, mark the run as failed in the database with the
        appropriate error message, and clean up any partial Arrow files.

    Execution Flow:
        1. Create repo directory and write a basic `batho.yaml`.
        2. Mock `CodeGraphIndexer`'s `build_graph` method to raise a `ValueError`.
        3. Run `run_build` and assert `res.success` is False.
        4. Verify that the build run status in the Arrow Bundle is recorded as "failed".
        5. Verify that the exception message is saved as the error message.

    Expectations:
        - Robust error handling: exceptions are caught and reported in the build result.
        - Run state is updated to "failed" on-disk to prevent downstream operations from reading corrupt runs.
    """
    root = tmp_path / "repo"
    root.mkdir()
    
    # Write a simple config
    (root / "batho.yaml").write_text("paths:\n  artifact_dir: .batho/artifact\n", encoding="utf-8")
    
    # Force a failure during the build graph stage by mocking CodeGraphIndexer
    with patch("batho.modules.graph.builder.codegraph.CodeGraphIndexer") as mock_indexer_cls:
        mock_indexer = mock_indexer_cls.return_value.__enter__.return_value
        mock_indexer.build_graph.side_effect = ValueError("Mocked build failure")
        mock_indexer.build_stats = {"files_parsed": 1, "files_cached": 0}
        mock_indexer.get_unindexed_files.return_value = []
        
        options = BuildOptions(root=root, force_full=True)
        res = run_build(options)
        assert res.success is False
        assert any("Mocked build failure" in w for w in res.warnings)
            
    # Verify that run was marked as failed in Arrow Bundle
    db = BathoBundle(root)
    runs = db._reader.get_all_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["error_message"] == "Mocked build failure"


def test_case_insensitive_collision_warning(tmp_path: Path):
    """Verify that case-insensitive duplicates issue a warning on build/patch.

    Scenario:
        On a case-insensitive filesystem (or in an environment emulating one), two files exist
        whose paths differ only by case (e.g., `Index.py` and `index.py`).
        The build engine should proceed but emit a clear warning notifying the user of potential collisions.

    Execution Flow:
        1. Create two files `Index.py` and `index.py` with distinct contents.
        2. Mock filesystem walking to return both files.
        3. Mock `is_filesystem_case_insensitive` to return True.
        4. Run the build pipeline.
        5. Verify that the build succeeds but produces warnings referencing "Case-insensitive path collision".

    Expectations:
        - Files are built successfully, but the potential filesystem conflict is logged as a warning.
    """
    # Write two files with case-colliding names
    (tmp_path / "Index.py").write_text("class Index: pass")
    (tmp_path / "index.py").write_text("class index: pass")
    
    with patch("batho.modules.graph.builder.codegraph.walk_ignored_filtered", return_value=[(tmp_path, [], ["Index.py", "index.py"])]):
        with patch("pathlib.Path.is_file", return_value=True):
            with patch("batho.utils.path_sanitizer.is_filesystem_case_insensitive", return_value=True):
                options = BuildOptions(root=tmp_path, force_full=True, verbose=False)
                res = run_build(options)
                
                # Assert build succeeded but has collision warnings
                assert res.success
                assert any("Case-insensitive path collision detected" in w for w in res.warnings)


def test_oversized_file_opaque_tracking(tmp_path: Path):
    """Verify that files exceeding max_file_size_kb are skipped from AST parsing, log warnings, and are saved as opaque snapshots.

    Scenario:
        The repository contains a file whose size exceeds the user's or system's max file size limit (configured in KB).
        The build should not fail; instead, it should skip AST parsing for this file, log a warning,
        and write it as an "opaque snapshot" (is_indexed=False) in the file tracking records.

    Execution Flow:
        1. Write a small file (`small_file.py`) and an oversized file (`large_file.py`).
        2. Run build specifying `max_file_size_kb=1`.
        3. Assert that the build succeeds.
        4. Capture logger warnings and assert that "file_exceeds_max_size_limit" warning was emitted.
        5. Open the `BathoBundle` database and query tracking for the large file.
        6. Assert that the large file is indeed tracked but with `is_indexed` set to False.

    Expectations:
        - Robust fallback for large files: they are not parsed but are still tracked in the index.
        - System warning is generated.
    """
    # Write a small file to make sure build succeeds
    (tmp_path / "small_file.py").write_text("x = 1")

    # Legacy skip mode: files over max_file_size_kb are dropped (the default
    # "outline" mode would still index a 5 KB file below the outline cap).
    (tmp_path / "batho.yaml").write_text("indexer:\n  oversize_mode: skip\n")

    # Write a file that is large (e.g. ~5 KB, exceeding 1 KB limit)
    large_file = tmp_path / "large_file.py"
    large_file.write_text("class BigClass:\n" + "\n".join(f"    def method_{i}(self): pass" for i in range(150)))

    # Run build with max_file_size_kb=1 (meaning 1 KB limit)
    options = BuildOptions(root=tmp_path, force_full=True, verbose=False, max_file_size_kb=1)
    with patch("batho.modules.extraction.pipeline.logger.warning") as mock_warning:
        res = run_build(options)
        
        assert res.success
        
        # Verify that warning was logged
        calls = [call[0] for call in mock_warning.call_args_list]
        assert any(args[0] == "file_exceeds_max_size_limit" for args in calls)
    
    # Verify it is saved as an opaque snapshot in the database (file_tracking has it with is_indexed=False)
    db = BathoBundle(tmp_path)
    tracking = db.get_file_tracking(large_file.name)
    assert tracking is not None
    assert not tracking["is_indexed"]


def test_oversized_file_outline_indexing(tmp_path: Path):
    """Default oversize_mode="outline" indexes files between max_file_size_kb
    and oversize_outline_max_kb instead of dropping them from the graph.

    Scenario:
        Same ~5 KB file with max_file_size_kb=1, but no batho.yaml override —
        the default outline mode keeps the file indexed (is_indexed=True) and
        its definitions are present in the graph.
    """
    (tmp_path / "small_file.py").write_text("x = 1")

    large_file = tmp_path / "large_file.py"
    large_file.write_text(
        "class BigClass:\n"
        + "\n".join(f"    def method_{i}(self): pass" for i in range(150))
    )

    options = BuildOptions(
        root=tmp_path, force_full=True, verbose=False, max_file_size_kb=1
    )
    res = run_build(options)
    assert res.success

    db = BathoBundle(tmp_path)
    tracking = db.get_file_tracking(large_file.name)
    assert tracking is not None
    assert tracking["is_indexed"]


def test_run_rule_completion_pass_stamps_module_entities(tmp_path: Path):
    """Synthesized entities are minted post-extraction, so worker-side
    per-file rule evaluation never sees them. The shared completion pass
    must evaluate them in memory before serialization — converging build
    with `plugins apply` semantics."""
    from types import SimpleNamespace

    from batho.core.schemas import Entity, EntityType
    from batho.orchestrator.build import _run_rule_completion_pass

    root = tmp_path / "repo"
    root.mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")

    mod = Entity(
        type=EntityType.MODULE, name="test_x",
        file=str(root / "tests" / "test_x.py"),
        start_line=1, end_line=1, signature="tests.test_x",
        metadata={"synthesized": True, "module_path": "tests.test_x"},
        id_override="batho pip batho 2.0.0 tests/test_x/",
    )
    helper_mod = Entity(
        type=EntityType.MODULE, name="a",
        file=str(root / "src" / "a.py"),
        start_line=1, end_line=1, signature="src.a",
        metadata={"synthesized": True, "module_path": "src.a"},
        id_override="batho pip batho 2.0.0 src/a/",
    )
    graph = SimpleNamespace(entities={mod.id: mod, helper_mod.id: helper_mod})
    cfg = {
        "rules": {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_inline": [{
                "rule_id": "quarantine-test-noise",
                "name": "quarantine-test-noise",
                "description": "quarantine test path modules",
                "severity": "warning",
                "priority": 10,
                "enabled": True,
                "matchers": {"file_patterns": ["**/tests/**"]},
                "actions": {"metadata": {"bsg.quarantined": True}},
            }],
        }
    }
    result = _run_rule_completion_pass(graph, cfg, root)
    assert result["evaluated"] == 2
    assert result["hits"].get("quarantine-test-noise") == 1
    stamped = graph.entities[mod.id].metadata or {}
    assert stamped.get("bsg.quarantined") is True, (
        f"test-path module entity must be quarantined at build: {stamped}"
    )
    assert "quarantine-test-noise" in (stamped.get("bsg.rules") or [])
    clean = graph.entities[helper_mod.id].metadata or {}
    assert clean.get("bsg.quarantined") is not True


def test_run_rule_completion_pass_disabled(tmp_path: Path):
    """Rules disabled → no-op, zero evaluated, no crash."""
    from types import SimpleNamespace

    from batho.core.schemas import Entity, EntityType
    from batho.orchestrator.build import _run_rule_completion_pass

    root = tmp_path / "repo"
    root.mkdir()
    mod = Entity(
        type=EntityType.MODULE, name="m", file=str(root / "m.py"),
        start_line=1, end_line=1, signature="m",
        metadata={"synthesized": True},
        id_override="x/y/",
    )
    graph = SimpleNamespace(entities={mod.id: mod})
    assert _run_rule_completion_pass(graph, {"rules": {"enabled": False}}, root)["evaluated"] == 0
    assert (graph.entities[mod.id].metadata or {}).get("bsg.quarantined") is None


def test_run_rule_completion_pass_stub_postpass_rules(tmp_path: Path):
    """Rules referencing post-pass keys (stub_resolution_state) can only
    match final resolution outcomes. The completion pass re-evaluates them
    over contextual stubs and feeds stamps into the persistence channel —
    additive-only, resolution entries preserved."""
    from types import SimpleNamespace

    from batho.core.schemas import Entity, EntityType
    from batho.orchestrator.build import _run_rule_completion_pass

    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = write_text('f')\n")

    pruned_stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL, name="write_text",
        file=str(root / "src" / "a.py"),
        start_line=1, end_line=1,
        metadata={
            "stub_resolution_state": "pruned",
            "caller_scope": "src/a",
        },
        id_override="unresolved:write_text:src/a.py:1",
    )
    pending_stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL, name="resolve",
        file=str(root / "src" / "a.py"),
        start_line=2, end_line=2,
        metadata={"stub_resolution_state": "pending"},
        id_override="unresolved:resolve:src/a.py:2",
    )
    graph = SimpleNamespace(entities={
        pruned_stub.id: pruned_stub, pending_stub.id: pending_stub,
    })
    cfg = {
        "rules": {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_inline": [{
                "rule_id": "quarantine-pruned",
                "name": "quarantine-pruned",
                "description": "quarantine pruned stubs",
                "severity": "warning",
                "priority": 10,
                "enabled": True,
                "matchers": {
                    "metadata_conditions": [
                        {"key": "stub_resolution_state", "operator": "eq", "value": "pruned"},
                    ],
                },
                "actions": {"metadata": {"bsg.quarantined": True}},
            }],
        }
    }
    channel: dict = {
        pruned_stub.id: {"stub_resolution_state": "pruned", "resolution_confidence": 0.9},
    }
    result = _run_rule_completion_pass(graph, cfg, root, stub_meta_channel=channel)
    assert result["evaluated"] == 2
    assert result["hits"].get("quarantine-pruned") == 1
    # in-memory stamp on the pruned stub only
    assert (graph.entities[pruned_stub.id].metadata or {}).get("bsg.quarantined") is True
    assert (graph.entities[pending_stub.id].metadata or {}).get("bsg.quarantined") is None
    # channel merge: resolution entries preserved, stamps added
    entry = channel[pruned_stub.id]
    assert entry["stub_resolution_state"] == "pruned"  # resolution entry intact
    assert entry["resolution_confidence"] == 0.9
    assert entry["bsg.quarantined"] is True
    assert "quarantine-pruned" in (entry.get("bsg.rules") or [])
    # pending stub: no diff → no channel entry beyond what existed
    assert pending_stub.id not in channel


def test_run_rule_completion_pass_skips_non_stub_postpass_ruleless(tmp_path: Path):
    """No post-pass-key rules loaded → stubs are not re-evaluated at all
    (zero cost), synthesized entities still are."""
    from types import SimpleNamespace

    from batho.core.schemas import Entity, EntityType
    from batho.orchestrator.build import _run_rule_completion_pass

    root = tmp_path / "repo"
    root.mkdir()
    stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL, name="x",
        file=str(root / "a.py"), start_line=1, end_line=1,
        metadata={"stub_resolution_state": "pruned"},
        id_override="unresolved:x:a.py:1",
    )
    graph = SimpleNamespace(entities={stub.id: stub})
    cfg = {
        "rules": {
            "enabled": True,
            "auto_load_all_plugins": False,
            "builtin_plugins": [],
            "custom_rules_inline": [{
                "rule_id": "name-only-rule",
                "name": "name-only-rule",
                "description": "name-only probe",
                "severity": "info",
                "priority": 10,
                "enabled": True,
                "matchers": {"name_patterns": ["never-matches-anything"]},
                "actions": {"metadata": {"bsg.never": True}},
            }],
        }
    }
    channel: dict = {}
    result = _run_rule_completion_pass(graph, cfg, root, stub_meta_channel=channel)
    assert result["evaluated"] == 0  # stub not re-evaluated — no post-pass rules exist
    assert channel == {}


def test_agent_layer_survives_full_rebuild(tmp_path: Path):
    """Spec-03 A2 — the deletion-contract regression guard.

    `.batho/agent/` is never deleted by any rebuild — survival is a
    contract guarded by this test, not an accident of deletion ordering.
    A failure here means the agent layer (decisions, journal, plugins)
    silently died with a build, which is exactly the data-loss event the
    layer exists to prevent.
    """
    (tmp_path / "x.py").write_text("x = 1\n")

    # First build so the artifact exists for the full rebuild to delete.
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, f"seed build failed: {res.errors}"

    # Seed agent-layer files across every subdir + the journal.
    agent = tmp_path / ".batho" / "agent"
    seeded = {
        agent / "decisions" / "decisions.json": '{"schema": "batho.community_decisions.v2"}',
        agent / "journal.jsonl": '{"schema": "batho.agent_journal.v1"}\n',
        agent / "plugins" / "custom.yaml": "schema_version: bsg-plugin.v2\n",
    }
    for path, content in seeded.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    # Full rebuild — the deletion event the contract governs.
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, f"rebuild failed: {res.errors}"

    for path, content in seeded.items():
        assert path.exists(), f"agent layer file deleted by rebuild: {path}"
        assert path.read_text(encoding="utf-8") == content, (
            f"agent layer file modified by rebuild: {path}"
        )


def _review_stats(root: Path) -> dict:
    """The review bundle's stats.json ({} when absent)."""
    import json as _json

    p = root / ".batho" / "review" / "stats.json"
    return _json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _community_row_count(root: Path) -> int:
    from batho.mcp.community_summaries import load_communities
    from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir

    return len(load_communities(resolve_bundle_dir(root)))


def test_build_creates_agent_layout(tmp_path: Path):
    """Spec-03 §9 criterion 1: `.batho/agent/{decisions,plugins}/` exists
    after any build — the existence half of the agent-layer contract."""
    (tmp_path / "x.py").write_text("x = 1\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert (tmp_path / ".batho" / "agent" / "decisions").is_dir()
    assert (tmp_path / ".batho" / "agent" / "plugins").is_dir()


def test_build_agent_layout_failure_never_fails_build(tmp_path: Path, monkeypatch):
    """Best-effort posture: a layout-init failure (permissions) degrades to
    the `agent_layout_init_failed` warning event, never a failed build."""
    import batho.modules.agent_layer as agent_layer

    (tmp_path / "x.py").write_text("x = 1\n")

    def _boom(root):
        raise PermissionError("simulated mkdir failure")

    monkeypatch.setattr(agent_layer, "ensure_agent_layout", _boom)
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings


def test_build_completion_pass_hits_merge_into_plugin_hits(tmp_path: Path, monkeypatch):
    """cb9d4831d713: completion-pass hits aggregate into plugin_hits too —
    plugin_hits is defined as the per-rule hit sum, so a completion-only
    rule must not leave its plugin absent from plugin_hits while present in
    rule_hits. per_rule stays worker-time-only by documented contract."""
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer
    from batho.modules.storage.arrow_bundle import get_bundle

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")

    real_build_graph = CodeGraphIndexer.build_graph

    def _wrapped(self, *args, **kwargs):
        graph = real_build_graph(self, *args, **kwargs)
        rules_stats = self.build_stats.setdefault("rules", {})
        rules_stats.setdefault("rule_stats_payload", {
            "schema_version": "rule-stats.v1",
            "rules_fingerprint": "test-fingerprint",
            "rules_loaded": 1,
            "rules_loaded_names": ["quarantine-pruned-stubs"],
            "entities_updated": 0,
            "rule_hits": {},
            "plugin_hits": {},
            "rule_perf": {},
            "interception_totals": {},
            "plugin_files": {},
            "per_rule": [],
        })
        # Completion-pass-only rule: keyed on stub_resolution_state, so
        # worker-time telemetry never sees its hits.
        self.rule_completion_stats = {
            "evaluated": 3,
            "hits": {"quarantine-pruned-stubs": 3},
            "plugins": {"quarantine-pruned-stubs": "custom_dir:quarantine.yaml"},
        }
        return graph

    monkeypatch.setattr(CodeGraphIndexer, "build_graph", _wrapped)
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings

    db = get_bundle(tmp_path)
    rid = db.get_latest_run_id()
    arts = db.get_run_artifacts(db.get_run_internal_id(rid)) or {}
    rs = arts.get("rule_stats") or {}
    assert rs.get("run_kind") == "build"
    assert (rs.get("rule_hits") or {}).get("quarantine-pruned-stubs") == 3
    perf = (rs.get("rule_perf") or {}).get("quarantine-pruned-stubs") or {}
    assert perf.get("hits") == 3
    assert perf.get("plugin") == "custom_dir:quarantine.yaml"
    assert (rs.get("plugin_hits") or {}).get("custom_dir:quarantine.yaml") == 3
    # per_rule documented as worker-time-only: no row for the
    # completion-pass-only rule.
    assert not any(
        r.get("rule") == "quarantine-pruned-stubs"
        for r in (rs.get("per_rule") or [])
    )


def test_build_communities_cleared_when_detection_disabled(tmp_path: Path):
    """c77c8646a036 (disabled half): flipping `community_detection.enabled`
    to false after a community-bearing build must truncate communities.ipc
    to an empty table — downstream observes the true zero-community state,
    not stale rows masquerading as fresh."""
    from batho.core.config.loader import reload_config

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")
    (tmp_path / "b.py").write_text("import a\n\ndef fb():\n    return a.fa()\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert _community_row_count(tmp_path) > 0, "fixture produced no communities"
    assert _review_stats(tmp_path).get("communities", 0) > 0

    (tmp_path / "batho.yaml").write_text(
        "community_detection:\n  enabled: false\n", encoding="utf-8"
    )
    reload_config()
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings

    assert _community_row_count(tmp_path) == 0, (
        "detection-disabled rebuild left stale community rows"
    )
    assert _review_stats(tmp_path).get("communities") == 0
    reload_config()


def test_build_detection_failure_no_stale_masquerade(tmp_path: Path, monkeypatch):
    """c77c8646a036 (failure half): a detection exception must not let the
    review bundle regenerate fresh stats over stale rows — the run degrades
    to the zero-state bundle instead."""
    import batho.modules.graph.community as community_mod

    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")
    (tmp_path / "b.py").write_text("import a\n\ndef fb():\n    return a.fa()\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert _community_row_count(tmp_path) > 0, "fixture produced no communities"

    def _boom(graph, cfg):
        raise RuntimeError("simulated detection failure")

    monkeypatch.setattr(community_mod, "detect_communities", _boom)
    res = run_build(BuildOptions(root=tmp_path, force_full=True, verbose=False))
    assert res.success, res.warnings
    assert _review_stats(tmp_path).get("communities") == 0, (
        "review bundle presented stale communities as fresh"
    )


def test_no_plugins_unloads_rule_engine(monkeypatch):
    """P2 (--no-plugins semantics): the flag must disable rule loading —
    rules.custom_rules_dir and builtin packs load through
    load_effective_rules, which reads rules.* config independently in the
    parent and in every spawn worker, so the plugin-host-only flag never
    reached it (a --no-plugins build still ran 212 rules). The orchestrator
    now sets BATHO_RULES_ENABLED=false, which the config loader honors and
    spawned workers inherit."""
    import os

    from batho.orchestrator.build import _apply_no_plugins_env

    # The helper writes os.environ directly; save/restore explicitly so the
    # write cannot leak into later tests (monkeypatch.delenv on an absent
    # var registers no undo).
    saved = os.environ.pop("BATHO_RULES_ENABLED", None)
    try:
        _apply_no_plugins_env(True)
        assert os.environ["BATHO_RULES_ENABLED"] == "false"

        # An explicit BATHO_RULES_ENABLED in the environment wins.
        os.environ["BATHO_RULES_ENABLED"] = "true"
        _apply_no_plugins_env(True)
        assert os.environ["BATHO_RULES_ENABLED"] == "true"

        # Flag off is a no-op — the env var is not introduced.
        del os.environ["BATHO_RULES_ENABLED"]
        _apply_no_plugins_env(False)
        assert "BATHO_RULES_ENABLED" not in os.environ
    finally:
        if saved is None:
            os.environ.pop("BATHO_RULES_ENABLED", None)
        else:
            os.environ["BATHO_RULES_ENABLED"] = saved
