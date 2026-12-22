"""tests/integration/orchestrator/test_orchestrator_patch.py — behaviour-split from tests/integration/orchestrator/test_orchestrator_patch.py."""

from __future__ import annotations

import threading

from pathlib import Path

import pytest

from batho.orchestrator.build import BuildOptions, run_build

from batho.orchestrator.patch import PatchOptions, run_patch

from batho.utils.file_io import InterProcessLock
from tests.integration.modules.graph.test_graph_alias_resolution_e2e import _write as _w


def _community_rows(root: Path) -> list[dict]:
    from batho.mcp.community_summaries import load_communities
    from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir

    return load_communities(resolve_bundle_dir(root))

def _write_quarantine_plugin(root: Path) -> None:
    pdir = root / ".batho" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "q.yaml").write_text(
        """schema_version: bsg-plugin.v2
plugin_id: q_p
name: Q P
version: 1.0.0
enabled: true
rules:
  - rule_id: quarantine-gc
    name: quarantine-gc
    description: quarantine gc entities
    severity: warning
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["gc"]
    actions:
      metadata:
        bsg.quarantined: true
  - rule_id: tag-domain
    name: tag-domain
    description: tag domain entities
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["f*"]
    actions:
      metadata:
        bsg.domain: authz
""",
        encoding="utf-8",
    )
    (root / "batho.yaml").write_text(
        "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
        "  builtin_plugins: []\n  custom_rules_dir: .batho/plugins\n"
        "community_detection:\n  enabled: true\n  domain_grouping: true\n",
        encoding="utf-8",
    )

def _run_telemetry(root: Path) -> dict:
    """Latest run's telemetry_metrics dict (None-safe)."""
    from batho.modules.storage.arrow_bundle import get_bundle

    db = get_bundle(root)
    rid = db.get_latest_run_id()
    iid = db.get_run_internal_id(rid)
    arts = db.get_run_artifacts(iid) or {}
    return arts.get("telemetry_metrics") or {}

def _tracked_on_disk(root: Path) -> int:
    """Tracked paths that exist on disk (excludes synthetic rows like
    ``__external_symbols__``)."""
    from batho.modules.storage.arrow_bundle import get_bundle

    return sum(
        1 for p in get_bundle(root).get_all_file_tracking() if (root / p).is_file()
    )

def _pin_fingerprint(monkeypatch, value: str = "d" * 64) -> None:
    """Force ``fingerprint_from_host`` to return *value* on the patch run."""
    import batho_plugin.fingerprint as fp_mod

    monkeypatch.setattr(fp_mod, "fingerprint_from_host", lambda h: value)

def test_patch_lock_contention(tmp_path: Path):
    """Verify that concurrent patch runs fail immediately and gracefully with a lock conflict error.

    Scenario:
        The repository is initialized with a build. A process acquires and holds the repository's `.batho/batho.lock` file.
        While the lock is held, we trigger `run_patch`.
        The patch operation must fail gracefully immediately without corrupting the active on-disk indexes.

    Execution Flow:
        1. Initialize repo with a small python file.
        2. Run a full build to create the initial Batho bundle.
        3. Identify the lock file path: `.batho/batho.lock`.
        4. Acquire the lock via `InterProcessLock`.
        5. Within the lock context, make a modification to the file and execute `run_patch`.
        6. Assert that the patch result success is False.
        7. Verify that warnings about "already running" or "lock" are present in the patch result.

    Expectations:
        - Patch operations respect exclusive process-wide locking.
        - Failures are clean and prevent concurrent write contamination.
    """
    # First, run a build to create the initial bundle
    (tmp_path / "main.py").write_text("def hello(): pass")
    res = run_build(BuildOptions(root=tmp_path, force_full=True))
    assert res.success

    # Acquire the inter-process lock on the repository lock file path
    lock_file = tmp_path / ".batho" / "batho.lock"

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
        # With the lock held elsewhere, try to run a patch
        (tmp_path / "main.py").write_text("def hello(): pass\n# modified")

        patch_res = run_patch(PatchOptions(root=tmp_path, verbose=False))
        assert patch_res.success is False
        assert any(
            "already running" in w.lower() or "lock" in w.lower()
            for w in patch_res.warnings
        )
    finally:
        release.set()
        holder.join(timeout=30)


def test_patch_delete_only_no_crash(tmp_path: Path):
    """Verify that a patch run with only file deletions does not crash with NameError.

    Scenario:
        A repo is built with two files. One file is deleted, leaving no added/modified
        files — only a deletion. The patch must handle this gracefully without
        referencing an undefined `indexer` variable.

    Execution Flow:
        1. Create a repo with two Python files.
        2. Run a full build to create the initial Batho bundle.
        3. Delete one file (leaving the other unchanged).
        4. Run `run_patch` — must succeed without NameError.
        5. Delete the remaining file.
        6. Run `run_patch` again — must still succeed.

    Expectations:
        - Delete-only patch runs return PatchResult(success=True).
        - No NameError or AttributeError is raised.
    """
    (tmp_path / "main.py").write_text("def hello(): pass")
    (tmp_path / "utils.py").write_text("def helper(): pass")
    res = run_build(BuildOptions(root=tmp_path, force_full=True))
    assert res.success

    # Delete one file — patch should handle delete-only gracefully
    (tmp_path / "utils.py").unlink()
    patch_res = run_patch(PatchOptions(root=tmp_path, verbose=False))
    assert patch_res.success

    # Delete the remaining file — still delete-only
    (tmp_path / "main.py").unlink()
    patch_res = run_patch(PatchOptions(root=tmp_path, verbose=False))
    assert patch_res.success


def test_filter_legacy_hash_diffs_drops_file_level_hash_churn():
    from batho.modules.graph.diff_engine.node_diff import (
        NodeDiff,
        diff_file_nodes,
    )
    from batho.orchestrator.patch import _filter_legacy_hash_diffs

    old = [
        {
            "id": "e1",
            "name": "a",
            "type": "FUNCTION",
            "start_line": 1,
            "end_line": 2,
            "signature": "a()",
            "content_hash": "file-hash",
        },
        {
            "id": "e2",
            "name": "b",
            "type": "FUNCTION",
            "start_line": 3,
            "end_line": 4,
            "signature": "b()",
            "content_hash": "file-hash",
        },
    ]
    new = [
        {**old[0], "content_hash": "entity-hash-a"},
        {**old[1], "content_hash": "entity-hash-b"},
    ]
    diffs = diff_file_nodes(old, new, "x.py")
    assert diffs and all(
        d.change_kind == "modified" and set(d.changed_fields) == {"content_hash"}
        for d in diffs
    )
    assert _filter_legacy_hash_diffs(old, new, diffs, old_file_hash="file-hash") == []

    # A real tracked-field change must survive the legacy filter.
    new_changed = [dict(new[0], signature="a(x)"), new[1]]
    mixed_diffs = diff_file_nodes(old, new_changed, "x.py")
    filtered = _filter_legacy_hash_diffs(
        old, new_changed, mixed_diffs, old_file_hash="file-hash"
    )
    assert filtered
    assert any(
        "signature" in d.changed_fields for d in filtered if isinstance(d, NodeDiff)
    )

    # Per-entity old hashes are trustworthy: content_hash-only diffs remain.
    per_entity_old = [
        {**old[0], "content_hash": "old-a"},
        {**old[1], "content_hash": "old-b"},
    ]
    per_entity_new = [
        {**new[0], "content_hash": "new-a"},
        {**new[1], "content_hash": "new-b"},
    ]
    per_entity_diffs = diff_file_nodes(per_entity_old, per_entity_new, "x.py")
    assert (
        _filter_legacy_hash_diffs(
            per_entity_old,
            per_entity_new,
            per_entity_diffs,
            old_file_hash="file-hash",
        )
        == per_entity_diffs
    )


def test_apply_then_patch_counts_and_no_content_hash_churn(tmp_path: Path):
    """G3/G4: apply propagates telemetry + exact counts; adding a file then
    patching produces no plugin-fingerprint drift or content_hash-only churn."""
    from batho.core.config.loader import reload_config
    from batho.mcp.status import reconcile_counts
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _w(tmp_path, "a.py", "def fa():\n    return 1\n")
    _w(tmp_path, "b.py", "import a\n\ndef fb():\n    return a.fa()\n")
    # Plugin exists before build so build/apply/patch share one fingerprint.
    _write_quarantine_plugin(tmp_path)
    reload_config()
    try:
        res = run_build(BuildOptions(root=tmp_path, force_full=True))
        assert res.success, res.warnings

        db = BathoBundle(tmp_path)
        build_run = db.get_latest_run_id()
        build_artifacts = db.get_run_artifacts(db.get_run_internal_id(build_run)) or {}
        build_fp = (build_artifacts.get("telemetry_metrics") or {}).get(
            "plugin_fingerprint"
        )
        assert build_fp
        build_reconcile = reconcile_counts(db._reader)
        assert build_reconcile["status"] == "ok", build_reconcile
        assert build_reconcile["delta"] == {
            "entities": 0,
            "relationships": 0,
            "files": 0,
        }

        first_apply = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
        assert first_apply.success, first_apply.message
        db = BathoBundle(tmp_path)
        apply_run = db.get_latest_run_id()
        apply_artifacts = db.get_run_artifacts(db.get_run_internal_id(apply_run)) or {}
        assert (apply_artifacts.get("telemetry_metrics") or {}).get(
            "plugin_fingerprint"
        ) == build_fp
        apply_reconcile = reconcile_counts(db._reader)
        assert apply_reconcile["status"] == "ok", apply_reconcile

        # Second apply exercises the no-change branch and preserves telemetry.
        second_apply = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
        assert second_apply.success, second_apply.message
        db = BathoBundle(tmp_path)
        second_run = db.get_latest_run_id()
        second_artifacts = (
            db.get_run_artifacts(db.get_run_internal_id(second_run)) or {}
        )
        assert (second_artifacts.get("telemetry_metrics") or {}).get(
            "plugin_fingerprint"
        ) == build_fp
        assert reconcile_counts(db._reader)["status"] == "ok"

        _w(tmp_path, "c.py", "def fc():\n    return 3\n")
        patch_res = run_patch(PatchOptions(root=tmp_path, verbose=False))
        assert patch_res.success, patch_res.warnings
        assert not any("plugin_fingerprint_drift" in w for w in patch_res.warnings)
        assert patch_res.nodes_modified == 0
        assert patch_res.nodes_added >= 1

        db = BathoBundle(tmp_path)
        patch_reconcile = reconcile_counts(db._reader)
        assert patch_reconcile["status"] == "ok", patch_reconcile
        assert patch_reconcile["delta"] == {
            "entities": 0,
            "relationships": 0,
            "files": 0,
        }
        patch_run = db.get_latest_run_id()
        patch_rows = db._reader.get_file_changelog_raw(since_run_uuid=patch_run)
        assert not any(
            row.get("change_kind") == "modified"
            and list(row.get("changed_fields") or []) == ["content_hash"]
            for row in patch_rows
        )
    finally:
        reload_config()


def test_patch_community_rebuild_respects_persisted_metadata(tmp_path: Path):
    """COM-02: the patch-path rebuild used to construct entities with no
    `.metadata` — quarantine flags and domain tags persisted in agent_views
    silently degraded. `gc` is quarantined pre-patch; it must not appear in
    any rebuilt community, and bsg.domain must drive an L0 domain row."""
    from batho.core.config.loader import reload_config
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    _w(tmp_path, "a.py", "def fa():\n    return 1\n")
    _w(tmp_path, "b.py", "import a\n\ndef fb():\n    return a.fa()\n")
    _w(tmp_path, "c.py", "import a\n\ndef gc():\n    return a.fa()\n")
    res = run_build(BuildOptions(root=tmp_path, force_full=True))
    assert res.success, res.warnings

    _write_quarantine_plugin(tmp_path)
    reload_config()
    r = run_plugins_apply(PluginsApplyOptions(root=tmp_path))
    assert r.success, r.message

    _w(tmp_path, "d.py", "def fd():\n    return 4\n")
    pres = run_patch(PatchOptions(root=tmp_path, verbose=False))
    assert pres.success, pres.warnings

    rows = _community_rows(tmp_path)
    members = {eid for row in rows for eid in (row.get("member_entity_ids") or [])}
    assert members, "community rebuild produced no rows"
    assert not any(
        eid.endswith("::gc") for eid in members
    ), f"quarantined entity survived the patch rebuild: {members}"
    assert any(
        (row.get("level") or 0) == 0 and row.get("name") == "authz" for row in rows
    ), f"bsg.domain L0 group missing post-patch: {[r.get('name') for r in rows]}"
    reload_config()


def test_patch_preserves_agent_community_labels(tmp_path: Path, monkeypatch):
    """ORC-02: rebuild serializes fresh Community rows with empty llm_* —
    carry_forward_labels must re-stamp labels whose card input is unchanged
    (keyed on card_input_hash, not detection-order community_id)."""
    from batho.mcp.community_summaries import load_communities
    from batho.modules.graph.community_labels import (
        build_community_card,
        card_input_hash,
        community_edge_profiles,
    )
    from batho.modules.storage.arrow_bundle.bundle import (
        BathoBundle,
        resolve_bundle_dir,
    )
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.orchestrator.shared import load_graph_from_artifact

    _w(tmp_path, "a.py", "def alpha_fn():\n    return 1\n")
    _w(tmp_path, "b.py", "import a\n\ndef beta_fn():\n    return a.alpha_fn()\n")
    # raise the card budget so long tmp paths + bsg metadata don't trim
    # top_entities (digest must match the patch-side carry-forward)
    (tmp_path / "batho.yaml").write_text(
        "community_detection:\n  enabled: true\n  domain_grouping: false\n"
        "  max_card_tokens: 4000\n",
        encoding="utf-8",
    )
    res = run_build(BuildOptions(root=tmp_path, force_full=True))
    assert res.success, res.warnings

    db = BathoBundle(tmp_path)
    rows = load_communities(db._artifact_dir)
    assert rows, "build wrote no communities"
    run_uuid = db.get_latest_run_id()
    graph, _v, _t, _m = load_graph_from_artifact(
        db, db.get_run_internal_id(run_uuid), tmp_path
    )

    # stamp labels exactly the way the agent-driven applier does
    # (batho communities apply): llm_label + agent provenance + the card
    # digest carry_forward_labels keys on.
    edge_profiles = community_edge_profiles(graph, rows)
    by_id = {r.get("community_id"): r for r in rows}
    ordered = sorted(
        rows, key=lambda r: (r.get("level") or 0, r.get("community_id", 0))
    )
    stamped = 0
    for row in ordered:
        parent = by_id.get(row.get("parent_id"))
        parent_label = (parent or {}).get("llm_label") or (parent or {}).get(
            "heuristic_label"
        )
        card = build_community_card(
            row,
            graph,
            parent_label,
            4000,
            edge_profile=edge_profiles.get(row.get("community_id")),
        )
        name = ((card.get("top_entities") or [{}])[0].get("name") or "x").split("_")[0]
        row["llm_label"] = name
        row["label_source"] = "agent:test"
        row["label_model"] = "m1"
        row["label_input_hash"] = card_input_hash(card)
        stamped += 1
    assert stamped >= 1
    db.commit_simple_table("communities", rows, COMMUNITIES_SCHEMA, run_uuid)

    # patch: new unrelated file in a subdirectory — its entities cannot
    # file/dir-attach into the root community, so the labeled community's
    # card input is unchanged → label must survive the rebuild's fresh rows.
    _w(tmp_path, "sub/d.py", "def delta_fn():\n    return 4\n")

    pres = run_patch(PatchOptions(root=tmp_path, verbose=False))
    assert pres.success, pres.warnings

    post = _community_rows(tmp_path)
    assert any(
        r.get("llm_label") and r.get("label_source") == "agent:test" for r in post
    ), f"agent labels wiped by patch rebuild: {post}"


def test_reset_caches_before_graph_build(tmp_path: Path, monkeypatch):
    """ORC-04: package_roots.reset_caches must fire at run_patch top level —
    unconditionally, before the batch graph build consumes the caches."""
    import batho.modules.extraction.package_roots as pr
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer

    (tmp_path / "main.py").write_text("def hello(): pass")
    res = run_build(BuildOptions(root=tmp_path, force_full=True))
    assert res.success
    (tmp_path / "main.py").write_text("def hello(): return 1\n")

    order: list[str] = []
    real_reset = pr.reset_caches
    real_build = CodeGraphIndexer.build_graph
    monkeypatch.setattr(
        pr,
        "reset_caches",
        lambda *a, **k: order.append("reset") or real_reset(*a, **k),
    )
    monkeypatch.setattr(
        CodeGraphIndexer,
        "build_graph",
        lambda *a, **k: order.append("build_graph") or real_build(*a, **k),
    )

    pres = run_patch(PatchOptions(root=tmp_path, verbose=False))
    assert pres.success
    assert "reset" in order and "build_graph" in order
    assert order.index("reset") < order.index("build_graph")


def test_patch_persists_plugin_fingerprint(tmp_path: Path):
    """T23: a patch run records plugin provenance in run_artifacts telemetry."""
    (tmp_path / "main.py").write_text("def hello(): pass")
    assert run_build(BuildOptions(root=tmp_path, force_full=True)).success
    (tmp_path / "main.py").write_text("def hello(): return 1\n")
    assert run_patch(PatchOptions(root=tmp_path)).success
    tm = _run_telemetry(tmp_path)
    fp = tm.get("plugin_fingerprint")
    assert fp is not None and len(fp) == 64
    assert tm.get("plugin_fingerprint_drift") is False
    assert tm.get("metadata_schema") == "batho-meta.v2"


def test_patch_plugin_fingerprint_drift(tmp_path: Path, monkeypatch):
    """T23: a changed plugin fingerprint is reported as drift in the patch
    summary (warnings + telemetry flag)."""
    (tmp_path / "main.py").write_text("def hello(): pass")
    assert run_build(BuildOptions(root=tmp_path, force_full=True)).success
    base_fp = _run_telemetry(tmp_path).get("plugin_fingerprint")
    assert base_fp  # build recorded a fingerprint

    # Simulate a plugin-set change (e.g., pack version bump) by pinning the
    # fingerprint the patch computes.
    import batho_plugin.fingerprint as fp_mod

    monkeypatch.setattr(fp_mod, "fingerprint_from_host", lambda h: "d" * 64)
    (tmp_path / "main.py").write_text("def hello(): return 2\n")
    res = run_patch(PatchOptions(root=tmp_path))
    assert res.success
    assert any("plugin_fingerprint_drift" in w for w in res.warnings), res.warnings
    tm = _run_telemetry(tmp_path)
    assert tm.get("plugin_fingerprint_drift") is True
    assert tm.get("plugin_fingerprint") == "d" * 64


def test_patch_no_plugins_records_no_fingerprint(tmp_path: Path):
    """--no-plugins patch: no normal fingerprint in telemetry."""
    (tmp_path / "main.py").write_text("def hello(): pass")
    assert run_build(BuildOptions(root=tmp_path, force_full=True)).success
    (tmp_path / "main.py").write_text("def hello(): return 3\n")
    res = run_patch(PatchOptions(root=tmp_path, no_plugins=True))
    assert res.success
    tm = _run_telemetry(tmp_path)
    assert tm.get("plugin_fingerprint") is None


def test_patch_drift_escalates_to_full_reextract(tmp_path: Path, monkeypatch):
    """Drift + zero file changes: the change set escalates to every tracked
    file — a run is produced instead of the "No changes detected" return."""
    (tmp_path / "a.py").write_text("def fa():\n    return 1\n")
    (tmp_path / "b.py").write_text("def fb():\n    return 2\n")
    assert run_build(BuildOptions(root=tmp_path, force_full=True)).success
    expected = _tracked_on_disk(tmp_path)

    _pin_fingerprint(monkeypatch)
    res = run_patch(PatchOptions(root=tmp_path, verbose=False))

    assert res.success, res.warnings
    assert res.run_id
    assert res.changes_applied == expected
    assert res.modified == expected
    assert res.added == 0 and res.deleted == 0
    assert any("plugin_fingerprint_drift" in w for w in res.warnings)
    assert any("full re-extraction" in w for w in res.warnings)
    tm = _run_telemetry(tmp_path)
    assert tm.get("plugin_fingerprint_drift") is True
    assert tm.get("plugin_fingerprint") == "d" * 64
