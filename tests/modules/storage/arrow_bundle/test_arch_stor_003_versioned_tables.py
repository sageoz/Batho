"""Storage Wave 2E tests for versioned artifact tables (ARCH-STOR-003 / ARCH-XCUT-008 / ARCH-MCP-011).

Invariants:
- Every mutable artifact table, including communities and workspace_manifests,
  is committed as a generation-stamped ``<logical>.v<N>.ipc`` file.
- A cached reader observes a newly committed generation without an explicit
  invalidate call after the manifest's active path changes.
- The special non-versioned table class is gone from the manager module.
"""

from __future__ import annotations

import json
import re
import zipfile

import zstandard as zstd

from batho.modules.storage.arrow_bundle import manager as manager_mod
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.modules.storage.arrow_bundle.schemas import (
    BUNDLE_SCHEMA_VERSION,
    COMMUNITIES_SCHEMA,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

_VERSIONED_NAME_RE = re.compile(r"\.v\d+\.ipc$")


def _community_row(community_id: int, name: str) -> dict:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": 2,
        "file_count": 1,
        "top_entities": ["a", "b"],
        "description": "test",
        "file_paths": ["a.py"],
        "member_entity_ids": ["a", "b"],
        "is_singleton": False,
    }


def test_arch_stor_003_non_versioned_table_class_removed():
    assert not hasattr(manager_mod, "_NON_VERSIONED_TABLES")


def test_arch_stor_003_unpack_stamps_communities_and_workspace_manifests(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    cctx = zstd.ZstdCompressor(level=3)
    zip_path = tmp_path / "legacy.batho"
    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": 2,
        "active_files": {
            "communities": "communities.ipc",
            "workspace_manifests": "workspace_manifests.ipc",
        },
        "last_run_uuid": "r1",
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("communities.ipc.zst", cctx.compress(b"community-ipc"))
        zf.writestr("workspace_manifests.ipc.zst", cctx.compress(b"manifest-ipc"))

    dst = tmp_path / "dst"
    dst.mkdir()
    mgr = manager_mod.BathoBundleManager(dst)
    unpacked = mgr.unpack_artifact(zip_path)

    assert unpacked["active_files"]["communities"] == "communities.v2.ipc"
    assert unpacked["active_files"]["workspace_manifests"] == "workspace_manifests.v2.ipc"
    assert (dst / "communities.v2.ipc").exists()
    assert (dst / "workspace_manifests.v2.ipc").exists()
    assert not (dst / "communities.ipc").exists()
    assert not (dst / "workspace_manifests.ipc").exists()


def test_arch_stor_003_cached_reader_observes_new_generation(tmp_path):
    db = BathoBundle(tmp_path)
    db.artifact_dir.mkdir(parents=True, exist_ok=True)
    tmp = db.artifact_dir / "communities.tmp.ipc"
    write_simple_ipc([_community_row(0, "first")], COMMUNITIES_SCHEMA, tmp)
    db.update_simple_table("communities", tmp, "r1")

    manifest_before = json.loads((db.artifact_dir / "meta.json").read_text(encoding="utf-8"))
    first_name = manifest_before["active_files"]["communities"]
    assert _VERSIONED_NAME_RE.search(first_name), first_name
    assert not (db.artifact_dir / "communities.ipc").exists()

    reader = BathoBundleReader(db.artifact_dir)
    assert reader._get_table("communities").num_rows == 1

    tmp2 = db.artifact_dir / "communities.update.tmp.ipc"
    write_simple_ipc(
        [_community_row(0, "first"), _community_row(1, "second")],
        COMMUNITIES_SCHEMA,
        tmp2,
    )
    db.update_simple_table("communities", tmp2, "r2")

    manifest_after = json.loads((db.artifact_dir / "meta.json").read_text(encoding="utf-8"))
    second_name = manifest_after["active_files"]["communities"]
    assert _VERSIONED_NAME_RE.search(second_name), second_name
    assert second_name != first_name
    # Same long-lived reader instance: versioned active path changes and the
    # cached table is re-read without calling invalidate().
    rows = reader._get_table("communities").to_pylist()
    assert len(rows) == 2
    assert [r["name"] for r in rows] == ["first", "second"]


def test_arch_stor_003_build_writes_versioned_communities_and_workspace_manifests(
    tmp_path,
):
    from batho.orchestrator.build import BuildOptions, run_build

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text(
        "import a\n\ndef beta():\n    return a.alpha()\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'sample'\nversion = '0.1.0'\n", encoding="utf-8"
    )
    result = run_build(BuildOptions(root=root, force_full=True, verbose=False))
    assert result.success, result.warnings

    artifact = root / ".batho" / "artifact"
    manifest = json.loads((artifact / "meta.json").read_text(encoding="utf-8"))
    active = manifest["active_files"]
    for logical in ("communities", "workspace_manifests"):
        assert logical in active, active
        assert _VERSIONED_NAME_RE.search(active[logical]), active[logical]
        assert (artifact / active[logical]).exists()
        assert not (artifact / f"{logical}.ipc").exists()


def test_arch_stor_003_load_normalizes_legacy_directory_tables(tmp_path):
    from batho.orchestrator.load import LoadOptions, run_load

    source = tmp_path / "legacy_artifact"
    source.mkdir()
    (source / "communities.ipc").write_bytes(b"legacy-community-ipc")
    (source / "meta.json").write_text(
        json.dumps(
            {
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "generation": 3,
                "active_files": {"communities": "communities.ipc"},
                "last_run_uuid": "r1",
            }
        ),
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    result = run_load(
        LoadOptions(root=repo, artifact_path=source, rebuild_bsg=False)
    )
    assert result.success, result.message
    artifact = repo / ".batho" / "artifact"
    manifest = json.loads((artifact / "meta.json").read_text(encoding="utf-8"))
    assert manifest["active_files"]["communities"] == "communities.v3.ipc"
    assert (artifact / "communities.v3.ipc").exists()
    assert not (artifact / "communities.ipc").exists()
