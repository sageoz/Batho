"""ARCH-ORCH-006: patch config/telemetry/lock alignment with build."""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]


def _telemetry(root: Path) -> dict:
    from batho.modules.storage.arrow_bundle import get_bundle

    db = get_bundle(root)
    rid = db.get_latest_run_id()
    iid = db.get_run_internal_id(rid)
    arts = db.get_run_artifacts(iid) or {}
    return arts.get("telemetry_metrics") or {}


def test_arch_orch_006_patch_telemetry_matches_build_semantics(tmp_path: Path):
    from batho.orchestrator.build import BuildOptions, run_build
    from batho.orchestrator.patch import PatchOptions, run_patch

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return alpha()\n",
        encoding="utf-8",
    )
    (root / "b.py").write_text(
        "from a import alpha\n\ndef gamma():\n    return alpha()\n",
        encoding="utf-8",
    )
    (root / "empty.json").write_text("{}\n", encoding="utf-8")
    build_res = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert build_res.success, build_res.warnings
    build_tel = _telemetry(root)

    (root / "a.py").write_text(
        "def alpha():\n    return 2\n\ndef beta():\n    return alpha()\n",
        encoding="utf-8",
    )
    patch_res = run_patch(PatchOptions(root=root, verbose=False))
    assert patch_res.success, patch_res.warnings
    patch_tel = _telemetry(root)

    for key in ("files_indexed", "entity_count", "rel_count"):
        assert patch_tel.get(key) == build_tel.get(key), (
            key,
            build_tel.get(key),
            patch_tel.get(key),
        )
    assert build_tel.get("entity_count") == build_res.entity_count
    assert build_tel.get("rel_count") == build_res.relationship_count


def test_arch_orch_006_patch_honors_parallel_max_workers_config(
    tmp_path: Path, monkeypatch
):
    from batho.modules.graph.builder.codegraph import CodeGraphIndexer
    from batho.orchestrator.build import BuildOptions, run_build
    from batho.orchestrator.patch import PatchOptions, run_patch

    root = tmp_path / "repo"
    root.mkdir()
    (root / "batho.yaml").write_text(
        "bsg:\n  parallel:\n    enabled: true\n    max_workers: 1\n",
        encoding="utf-8",
    )
    for i in range(3):
        (root / f"m{i}.py").write_text(
            f"def fn_{i}():\n    return {i}\n", encoding="utf-8"
        )
    build_res = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert build_res.success, build_res.warnings

    captured: list[int | None] = []
    real_build = CodeGraphIndexer.build_graph

    def _spy(self, *args, **kwargs):
        captured.append(kwargs.get("max_workers"))
        return real_build(self, *args, **kwargs)

    monkeypatch.setattr(CodeGraphIndexer, "build_graph", _spy)
    (root / "m0.py").write_text("def fn_0():\n    return 10\n", encoding="utf-8")
    (root / "m1.py").write_text("def fn_1():\n    return 11\n", encoding="utf-8")
    patch_res = run_patch(PatchOptions(root=root, verbose=False))
    assert patch_res.success, patch_res.warnings
    assert captured, "patch never called build_graph"
    assert captured[0] == 1, f"configured max_workers=1 ignored: {captured}"


def test_arch_orch_006_patch_no_locals_probes():
    source = (_REPO / "batho" / "orchestrator" / "patch.py").read_text(encoding="utf-8")
    assert "'store' in locals()" not in source
    assert "'delta_store' in locals()" not in source
    assert "with lock:" in source
    assert "lock.__enter__()" not in source
