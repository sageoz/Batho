"""ARCH-ORCH-003: one shared lifecycle service drives every orchestrator.

Baseline evidence: batch-size estimation, RSS-guarded batch flush, run-id
generation, community refresh (detect -> label carry-forward -> journal
replay -> commit), completion-hit merging, workspace-manifest emission,
dependency-gate logging, entity view projections, run finalization, reverse
dependency aggregation, and lock handling were copy-pasted across
build/patch/plugins_apply/export/load/gc.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

_ORCH = Path(__file__).resolve().parents[2] / "batho" / "orchestrator"

_LIFECYCLE_HELPERS = (
    "apply_bsg_runtime_overrides",
    "cleanup_run_resources",
    "create_run_handle",
    "dependency_edge_lists",
    "emit_workspace_manifests",
    "estimate_batch_size_bytes",
    "finalize_run_enrich",
    "flush_batch_with_rss_guard",
    "generate_run_id",
    "load_communities_graph_from_artifact",
    "log_dependency_gate_and_skips",
    "log_effective_community_detection_config",
    "log_effective_memory_config",
    "mark_run_failed",
    "merge_completion_hits",
    "open_repo_lock",
    "project_agent_entities",
    "project_storage_delta_entities",
    "refresh_communities",
    "repo_mutation_lock",
    "resolve_ast_cache_dir",
    "try_acquire_repo_lock",
)

_DUPLICATED_LIFECYCLE_MODULES = ("build.py", "patch.py", "plugins_apply.py")

_FORBIDDEN_COPIED_BLOCKS = {
    "duplicate batch-size estimator": "def _estimate_batch_size_bytes",
    "duplicate run-id generator": "def _generate_run_id",
    "duplicate RSS flush logging": "rss_flush_released_memory",
    "duplicate workspace manifest emit": "workspace_manifests_emit_failed",
    "duplicate carry-forward logging": "community_labels_carry_failed",
    "duplicate community detection": "detect_communities(",
    "duplicate community carry-forward": "carry_forward_labels(",
    "duplicate journal replay": "replay_from_journal(",
    "duplicate completion-hit merge": "_merged_rule_hits",
    "duplicate table registration": "commit_simple_table(",
    "duplicate finalize tail": "finalize_run_artifacts(",
    "duplicate enrich collect": "collect_enrich_artifacts(",
    "duplicate enrich report write": "write_enrich_reports(",
    "duplicate lockstep admission": "Keep in lockstep",
}


def test_arch_orch_003_shared_lifecycle_module_exposes_helpers() -> None:
    from batho.orchestrator import lifecycle

    missing = [
        name
        for name in _LIFECYCLE_HELPERS
        if not callable(getattr(lifecycle, name, None))
    ]
    assert not missing, f"shared lifecycle helpers missing: {missing}"
    line_count = len(Path(lifecycle.__file__).read_text(encoding="utf-8").splitlines())
    assert line_count <= 800, f"shared lifecycle module is {line_count} LOC (>800)"


def test_arch_orch_003_no_copied_lifecycle_blocks() -> None:
    violations: list[str] = []
    for filename in _DUPLICATED_LIFECYCLE_MODULES:
        text = (_ORCH / filename).read_text(encoding="utf-8")
        for label, needle in _FORBIDDEN_COPIED_BLOCKS.items():
            if needle in text:
                violations.append(f"{filename}: {label}")
    export_text = (_ORCH / "export.py").read_text(encoding="utf-8")
    if "for file_path, targets in bsg_map.dependencies.items()" in export_text:
        violations.append("export.py: duplicate reverse-dependency aggregation")
    assert not violations, violations


def test_arch_orch_003_lock_handling_is_centralized() -> None:
    violations: list[str] = []
    for path in sorted(_ORCH.glob("*.py")):
        if path.name in {"shared.py", "lifecycle.py"}:
            continue
        text = path.read_text(encoding="utf-8")
        if "InterProcessLock" in text:
            violations.append(f"{path.name}: direct InterProcessLock use")
        if "lock.__enter__()" in text:
            violations.append(f"{path.name}: direct lock acquisition")
    assert not violations, violations


def test_arch_orch_003_merge_completion_hits_single_implementation() -> None:
    from batho.orchestrator.lifecycle import merge_completion_hits

    payload = {
        "schema_version": "rule-stats.v1",
        "rule_hits": {"r1": 1},
        "rule_perf": {"r1": {"plugin": "p1", "hits": 1, "match_calls": 1, "total_ns": 5, "avg_ns": 5}},
        "plugin_hits": {"p1": 1},
        "per_rule": [],
    }
    merged = merge_completion_hits(
        payload,
        {"r1": 2, "r2": 3},
        {"r1": "p1", "r2": "p2"},
    )
    assert merged["rule_hits"] == {"r1": 3, "r2": 3}
    assert merged["rule_perf"]["r1"]["hits"] == 3
    assert merged["rule_perf"]["r2"] == {
        "plugin": "p2",
        "hits": 3,
        "match_calls": 0,
        "total_ns": 0,
        "avg_ns": 0,
    }
    assert merged["plugin_hits"] == {"p1": 3, "p2": 3}
    assert merged["per_rule"] == []
    assert merge_completion_hits(None, {"r": 1}, {}) is None
    assert merge_completion_hits(payload, {}, {}) is payload


def test_arch_orch_003_entity_projections_shared() -> None:
    from batho.orchestrator.lifecycle import (
        project_agent_entities,
        project_storage_delta_entities,
    )

    ent = SimpleNamespace(
        id="e1",
        name="fn",
        type=SimpleNamespace(name="FUNCTION"),
        start_line=1,
        end_line=2,
        signature="def fn():",
        content_hash="h1",
        metadata={"bsg.category": "core"},
        to_dict=lambda view="agent": {
            "id": "e1",
            "name": "fn",
            "type": "FUNCTION",
            "entity_type": "FUNCTION",
            "start_line": 1,
            "end_line": 2,
            "signature": "def fn():",
            "content_hash": "h1",
            "metadata": {"bsg.category": "core"},
            "raw_content": "def fn(): pass",
            "leading_whitespace": "",
            "trailing_whitespace": "\n",
            "raw_bytes": 15,
            "start_byte": 0,
            "end_byte": 15,
            "parent_id": None,
            "ast_node_type": "function_definition",
            "children_order": 0,
        },
    )
    agent = project_agent_entities([ent])
    assert agent == [{
        "id": "e1",
        "name": "fn",
        "type": "FUNCTION",
        "start_line": 1,
        "end_line": 2,
        "signature": "def fn():",
        "content_hash": "h1",
        "metadata": {"bsg.category": "core"},
    }]
    storage = project_storage_delta_entities([ent])
    assert storage[0]["id"] == "e1"
    assert storage[0]["syntax_glue"] == {
        "leading_whitespace": "",
        "trailing_whitespace": "\n",
    }
    assert storage[0]["content_hash"] == "h1"


def test_arch_orch_003_dependency_edge_lists_shared() -> None:
    from batho.orchestrator.export import (
        _generate_dependencies_view,
        _generate_relationships_view,
    )

    bsg_map = SimpleNamespace(
        by_file={"a.py": [], "b.py": [], "c.py": []},
        dependencies={"a.py": {"c.py", "b.py"}, "b.py": {"c.py"}},
        relationships=[],
    )
    deps = _generate_dependencies_view(bsg_map)
    rel = _generate_relationships_view(bsg_map)
    assert deps["dependencies"] == [
        {"file": "a.py", "depends_on": ["b.py", "c.py"], "dependency_count": 2},
        {"file": "b.py", "depends_on": ["c.py"], "dependency_count": 1},
    ]
    assert deps["reverse_dependencies"] == [
        {"file": "b.py", "required_by": ["a.py"]},
        {"file": "c.py", "required_by": ["a.py", "b.py"]},
    ]
    assert rel["dependencies"] == deps["dependencies"]
    assert rel["reverse_dependencies"] == deps["reverse_dependencies"]


def test_arch_orch_003_build_patch_apply_use_shared_lifecycle(
    tmp_path: Path, monkeypatch
) -> None:
    import batho.orchestrator.build as build_mod
    import batho.orchestrator.patch as patch_mod
    import batho.orchestrator.plugins_apply as apply_mod

    calls: dict[str, int] = {
        "build.refresh_communities": 0,
        "build.finalize_run_enrich": 0,
        "patch.refresh_communities": 0,
        "patch.finalize_run_enrich": 0,
        "apply.refresh_communities": 0,
        "apply.finalize_run_enrich": 0,
    }

    def _spy(module_name: str, attr: str) -> None:
        real = getattr(monkeypatch_target(module_name), attr)

        def _wrapper(*args, **kwargs):
            calls[f"{module_name}.{attr}"] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(monkeypatch_target(module_name), attr, _wrapper)

    def monkeypatch_target(name: str):
        return {"build": build_mod, "patch": patch_mod, "apply": apply_mod}[name]

    for module_name in ("build", "patch", "apply"):
        for attr in ("refresh_communities", "finalize_run_enrich"):
            _spy(module_name, attr)

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text(
        "import a\n\ndef beta():\n    return a.alpha()\n", encoding="utf-8"
    )
    res = build_mod.run_build(
        build_mod.BuildOptions(root=root, force_full=True, max_workers=1)
    )
    assert res.success, res.warnings

    (root / "a.py").write_text("def alpha():\n    return 2\n", encoding="utf-8")
    pres = patch_mod.run_patch(patch_mod.PatchOptions(root=root, verbose=False))
    assert pres.success, pres.warnings

    # Seed a rules-enabled apply fixture on the built artifact.
    pdir = root / ".batho" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "noop.yaml").write_text(
        """schema_version: bsg-plugin.v2
plugin_id: noop_p
name: Noop P
version: 1.0.0
enabled: true
rules:
  - rule_id: noop-rule
    name: noop-rule
    description: matches nothing
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["zz-no-match"]
    actions:
      metadata:
        bsg.domain: noop
""",
        encoding="utf-8",
    )
    (root / "batho.yaml").write_text(
        "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
        "  builtin_plugins: []\n  custom_rules_dir: .batho/plugins\n",
        encoding="utf-8",
    )
    from batho.core.config.loader import reload_config

    reload_config()
    try:
        ares = apply_mod.run_plugins_apply(
            apply_mod.PluginsApplyOptions(root=root)
        )
        assert ares.success, ares.message
    finally:
        reload_config()

    assert calls["build.refresh_communities"] == 1
    assert calls["build.finalize_run_enrich"] == 1
    assert calls["patch.refresh_communities"] == 1
    assert calls["patch.finalize_run_enrich"] == 1
    assert calls["apply.refresh_communities"] == 1
    assert calls["apply.finalize_run_enrich"] == 1


def test_arch_orch_003_load_gc_use_shared_lifecycle(
    tmp_path: Path, monkeypatch
) -> None:
    import batho.orchestrator.gc as gc_mod
    import batho.orchestrator.load as load_mod
    import batho.orchestrator.refine_apply as refine_apply_mod
    import batho.orchestrator.communities_apply as communities_mod
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
    from batho.modules.storage.arrow_bundle.schemas import (
        BUNDLE_SCHEMA_VERSION,
        RUNS_SCHEMA,
    )
    from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

    src = tmp_path / "src"
    src.mkdir()
    artifact_dir = src / ".batho" / "artifact"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    mgr = BathoBundleManager(artifact_dir)
    write_simple_ipc(
        [{
            "run_uuid": "build_001",
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "started_at": "2024-01-01T00:00:00Z",
            "completed_at": "2024-01-01T00:00:01Z",
            "status": "completed",
            "git_commit": None,
            "git_branch": None,
            "root_path": "/test/repo",
            "entity_count": 1,
            "rel_count": 0,
            "file_count": 1,
            "duration_ms": 10,
            "error_message": None,
        }],
        RUNS_SCHEMA,
        artifact_dir / "runs.tmp.ipc",
    )
    mgr.commit_patch({"runs": artifact_dir / "runs.tmp.ipc"}, "build_001")
    zip_path = src / "export.batho"
    mgr.export_artifact(zip_path)

    hits: list[str] = []

    def _record(name: str) -> None:
        hits.append(name)

    import batho.orchestrator.lifecycle as lifecycle_mod

    real_lock = lifecycle_mod.repo_mutation_lock

    from contextlib import contextmanager

    @contextmanager
    def _lock_spy(root, **kwargs):
        _record(f"{root.name}:{kwargs.get('contended_event', '')}")
        with real_lock(root, **kwargs):
            yield

    for mod in (gc_mod, load_mod, refine_apply_mod, communities_mod):
        if hasattr(mod, "repo_mutation_lock"):
            monkeypatch.setattr(mod, "repo_mutation_lock", _lock_spy)

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / ".batho").mkdir()
    lres = load_mod.run_load(load_mod.LoadOptions(root=dst, artifact_path=zip_path))
    assert lres.success, lres.message

    db = BathoBundle(dst)
    gres = gc_mod.run_gc(gc_mod.GCOptions(root=dst, command="vacuum"))
    assert gres["success"], gres
    _ = db

    # Dry-run refine apply and communities apply still route through the
    # shared helper module surface (no local lock boilerplate).
    assert callable(load_mod.repo_mutation_lock)
    assert callable(gc_mod.repo_mutation_lock)
    assert callable(refine_apply_mod.repo_mutation_lock)
    assert callable(communities_mod.repo_mutation_lock)
    assert len(hits) >= 2
