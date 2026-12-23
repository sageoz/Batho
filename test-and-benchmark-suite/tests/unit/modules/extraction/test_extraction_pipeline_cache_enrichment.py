"""Unit coverage for extraction pipeline cache enrichment and helpers."""

from __future__ import annotations

from pathlib import Path

import msgpack
import pytest
import zstandard as zstd

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction import pipeline as pipeline_mod
from batho.modules.extraction.pipeline import (
    WorkerFailure,
    WorkerResult,
    _calculate_optimal_chunk_size,
    _canonical_relative_path,
    _close_worker_cache,
    _create_file_snapshot,
    _enrich_cached_entities,
    _lang_to_manager,
    _package_for_file,
    _process_file_worker_wrapper,
    _serialize_extraction_result,
    _trim_result_blobs,
    _update_cached_entity_file,
    _wrap_progress_callback,
)


def _entity(
    name: str,
    *,
    etype: EntityType = EntityType.FUNCTION,
    file: str = "/repo/main.py",
    start: int = 1,
    end: int = 2,
    start_byte: int = 0,
    end_byte: int = 1,
    metadata: dict | None = None,
    parent_id: str | None = None,
    id_override: str | None = None,
) -> Entity:
    return Entity(
        type=etype,
        name=name,
        file=file,
        start_line=start,
        end_line=end,
        start_byte=start_byte,
        end_byte=end_byte,
        metadata=metadata or {},
        parent_id=parent_id,
        id_override=id_override,
    )


def test_enrich_cached_entities_reconstructs_whitespace_and_hierarchy() -> None:
    content = (
        b"x\n  def outer():\n    def inner():\n        return 1\n"
        b"\xff\xfe\n"
    )
    outer = _entity("outer", start=2, end=5, start_byte=4, end_byte=44)
    inner = _entity("inner", start=3, end=4, start_byte=20, end_byte=44)
    glue = _entity(
        "glue",
        etype=EntityType.SYNTAX_GLUE,
        start=1,
        end=5,
        start_byte=44,
        end_byte=47,
    )
    bad_start = content.index(b"\xff\xfe")
    binary = _entity(
        "binary", start=6, end=6, start_byte=bad_start, end_byte=bad_start + 2
    )
    assert _enrich_cached_entities([outer, inner, glue, binary], b"", "main.py") == [outer, inner, glue, binary]

    result = _enrich_cached_entities([outer, inner, glue, binary], content, "main.py")
    by_name = {e.name: e for e in result}
    assert by_name["outer"].raw_content.startswith("def outer")
    assert by_name["outer"].content_hash
    assert by_name["inner"].parent_id == outer.id
    assert by_name["inner"].id in by_name["outer"].children_order
    assert by_name["glue"].type == EntityType.SYNTAX_GLUE
    assert by_name["glue"].leading_whitespace == ""
    assert by_name["glue"].children_order == []
    # invalid UTF-8 slice falls back to replacement decoding and keeps raw bytes
    assert by_name["binary"].raw_bytes == content[bad_start : bad_start + 2]
    assert "\ufffd" in by_name["binary"].raw_content


def test_serialize_extraction_result_stub_and_hit_metadata() -> None:
    outer = _entity(
        "outer",
        metadata={
            "is_exported": True,
            "bsg.rules": ["r1", "r2"],
            "receiver_aliases": {"pa": "pyarrow"},
            "bases": ["Base"],
            "implements": ["Iface"],
        },
    )
    stub = _entity(
        "stub_ref",
        etype=EntityType.UNRESOLVED,
        metadata={
            "caller_scope": outer.id,
            "target_name": "helpers.ref",
            "receiver_var": "helpers",
            "receiver_aliases": {"pa": "pyarrow"},
            "bsg.rules": ["r1"],
        },
        parent_id="wrong",
        id_override="unresolved:main::stub_ref",
    )
    orphan_stub = _entity(
        "orphan_ref",
        etype=EntityType.UNRESOLVED,
        metadata={"caller_scope": "/missing"},
        id_override="unresolved:main::orphan_ref",
    )
    glue = _entity("glue", etype=EntityType.SYNTAX_GLUE, start_byte=5, end_byte=6)
    rel = Relationship(
        source_id=outer.id,
        target_id=stub.id,
        type=RelationshipType.CALLS,
        metadata={"line_number": 3},
    )
    compressor = zstd.ZstdCompressor(level=1)
    hollow, rels, agent_blob, storage_blob, manifest, local_hits = (
        _serialize_extraction_result(
            [stub, outer, orphan_stub, glue],
            [rel],
            "main.py",
            "hash",
            compressor,
        )
    )
    topology = msgpack.unpackb(hollow)
    by_name = {node["name"]: node for node in topology}
    assert "glue" not in by_name
    assert by_name["stub_ref"]["receiver_aliases"] == {"pa": "pyarrow"}
    assert by_name["outer"]["bases"] == ["Base"]
    assert by_name["outer"]["implements"] == ["Iface"]
    assert by_name["outer"]["is_exported"] is True
    assert by_name["stub_ref"]["caller_scope"] == outer.id
    assert by_name["stub_ref"]["target_name"] == "helpers.ref"
    assert by_name["orphan_ref"]["caller_scope"] == "/missing"
    assert manifest == [
        {"name": "outer", "id": outer.id, "type": EntityType.FUNCTION.value}
    ]
    assert local_hits["entities_tagged"] == 2
    assert local_hits["rules_applied"] == 2
    assert local_hits["rule_hits"] == {"r1": 2, "r2": 1}
    decompressor = zstd.ZstdDecompressor()
    assert msgpack.unpackb(decompressor.decompress(rels))
    assert msgpack.unpackb(decompressor.decompress(agent_blob))
    assert msgpack.unpackb(decompressor.decompress(storage_blob))


def test_pipeline_path_language_and_package_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert _canonical_relative_path("C:\\repo\\src\\a.py", None) == "C:/repo/src/a.py"
    assert _canonical_relative_path("/repo/src/a.py", "/repo") == "src/a.py"
    assert _canonical_relative_path(str(tmp_path / "a.py"), str(tmp_path)) == "a.py"

    class _Host:
        def __init__(self, manager: str | None = None, boom: bool = False):
            self.manager = manager
            self.boom = boom

        def get_map(self, _name: str, language: str):
            if self.boom:
                raise RuntimeError("map fail")
            return {"manager": self.manager} if self.manager else {}

    import batho_plugin.runtime as runtime_mod

    monkeypatch.setattr(runtime_mod, "get_active_plugin_host", lambda: _Host("uv"))
    assert _lang_to_manager("python") == "uv"
    monkeypatch.setattr(runtime_mod, "get_active_plugin_host", lambda: _Host(boom=True))
    assert _lang_to_manager("python") == "pip"
    monkeypatch.setattr(
        runtime_mod, "get_active_plugin_host", lambda: (_ for _ in ()).throw(RuntimeError("no host"))
    )
    assert _lang_to_manager("unknown") is None

    pkg_map = {
        ".": [{"manager": "pip", "name": "root"}],
        "pkg": [{"manager": "npm", "name": "node"}, {"manager": "pip", "name": "py"}],
    }
    assert _package_for_file("src/a.py", None, {}) is None
    cache: dict[str, dict | None] = {}
    assert _package_for_file("pkg/a.py", pkg_map, cache)["name"] == "py"
    assert _package_for_file("other/x.py", pkg_map, cache)["name"] == "root"
    assert _package_for_file("pkg/a.ts", pkg_map, {})["name"] == "node"
    # unknown extension -> no manager -> first manifest in dir
    assert _package_for_file("pkg/blob.bin", pkg_map, {})["name"] == "node"


def test_pipeline_snapshot_rename_and_worker_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entity = _entity("f")
    renamed = _update_cached_entity_file([entity], "/repo/other.py")
    assert renamed[0].file == "/repo/other.py"
    assert renamed[0].id != entity.id
    assert _update_cached_entity_file([], "/repo/other.py") == []

    class _Cache:
        def __init__(self):
            self.snapshot = None

        def set_file_snapshot(self, snap):
            self.snapshot = snap

    cache = _Cache()
    glue = _entity("g", etype=EntityType.SYNTAX_GLUE). _evolve(
        raw_content="  ",
        start_byte=0,
        end_byte=2,
        content_hash="h1",
    )
    _create_file_snapshot("/repo/a.py", "hash", 10, [entity, glue], cache)
    snap = cache.snapshot
    assert snap.file_hash == "hash"
    assert len(snap.entity_ids) == 2
    assert snap.gap_sections and snap.gap_sections[0]["hash"] == "h1"

    result = WorkerResult("a.py", "h", b"", b"", b"agent", b"storage", [], {}, {})
    trimmed = _trim_result_blobs(result)
    assert trimmed.agent_blob is None and trimmed.storage_blob is None
    tuple_trimmed = _trim_result_blobs(tuple(result))
    assert isinstance(tuple_trimmed, WorkerResult)

    class _Closing:
        def __init__(self, boom: bool):
            self.boom = boom
            self.closed = False

        def close(self):
            self.closed = True
            if self.boom:
                raise RuntimeError("close fail")

    failing = _Closing(True)
    monkeypatch.setattr(pipeline_mod, "_WORKER_CACHE", failing)
    monkeypatch.setattr(pipeline_mod, "_WORKER_CACHE_KEY", ("x", None))
    _close_worker_cache()
    assert failing.closed
    assert pipeline_mod._WORKER_CACHE is None
    assert pipeline_mod._WORKER_CACHE_KEY is None
    _close_worker_cache()

    monkeypatch.setattr(
        pipeline_mod,
        "process_file_single_pass_worker",
        lambda *args: WorkerFailure(args[1], "opaque"),
    )
    fp, outcome = _process_file_worker_wrapper((Path("a.py"), "a.py"))
    assert fp == "a.py" and isinstance(outcome, WorkerFailure)


def test_chunk_sizing_and_progress_callback_guards() -> None:
    assert _calculate_optimal_chunk_size([], 4) == 50
    assert _calculate_optimal_chunk_size([1, 2], 0) == 50
    low_var = _calculate_optimal_chunk_size([100] * 100, 4)
    assert low_var == 70
    med_var = _calculate_optimal_chunk_size([1, 100] * 50, 4)
    assert med_var in (15, 35)
    high_var = _calculate_optimal_chunk_size([1] * 98 + [1000, 100000], 4)
    assert high_var > 0
    assert _calculate_optimal_chunk_size([1, 2], 10) == 1
    assert _calculate_optimal_chunk_size([1] * 100, 8) >= 5

    assert _wrap_progress_callback(None) is None
    seen: list[int] = []
    callback = _wrap_progress_callback(seen.append)
    callback(2)
    assert seen == [2]

    calls = {"n": 0}

    def _boom(_n: int) -> None:
        calls["n"] += 1
        raise RuntimeError("progress fail")

    guarded = _wrap_progress_callback(_boom)
    guarded(1)
    guarded(1)
    assert calls["n"] == 1
