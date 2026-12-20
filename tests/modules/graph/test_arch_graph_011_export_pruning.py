"""ARCH-GRAPH-011: is_exported survives hollow serialization and pruning."""

from __future__ import annotations

import shutil
from pathlib import Path

import msgpack
import pytest

from batho.core.config import ConfigRootNotSetError, get_active_root, set_active_root
from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.pipeline import _serialize_extraction_result
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph


def test_hollow_topology_preserves_is_exported() -> None:
    import zstandard as zstd

    entity = Entity(
        type=EntityType.FUNCTION,
        name="exported_fn",
        file="lib.py",
        start_line=1,
        end_line=2,
        metadata={"is_exported": True},
    )
    hollow, *_ = _serialize_extraction_result(
        entities=[entity],
        relationships=[],
        filepath="lib.py",
        content_hash="h",
        zstd_compressor=zstd.ZstdCompressor(level=3),
    )
    nodes = msgpack.unpackb(hollow)
    assert len(nodes) == 1
    assert nodes[0].get("is_exported") is True


def test_exported_symbol_metadata_survives_build_and_pruning(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_src = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "remediation"
        / "arch_graph_011_exported_symbol"
    )
    fixture_root = tmp_path / "repo"
    shutil.copytree(fixture_src, fixture_root)
    try:
        previous_root = get_active_root()
    except ConfigRootNotSetError:
        previous_root = None
    set_active_root(fixture_root)
    try:
        indexer = CodeGraphIndexer(
            cache_path=str(tmp_path / "cache"), root=str(fixture_root)
        )
        graph = indexer.build_graph(
            root=str(fixture_root),
            max_workers=1,
            ast_cache_enabled=False,
            skip_orphan_pruning=False,
        )
        by_name = {e.name: e for e in graph.entities.values()}
        exported = by_name.get("exported_helper")
        assert exported is not None, "exported helper was pruned from graph"
        assert exported.metadata.get("is_exported") is True
        exported_class = by_name.get("ExportedWidget")
        assert exported_class is not None
        assert exported_class.metadata.get("is_exported") is True

        # An isolated exported entity with no edges survives orphan pruning.
        isolated = Entity(
            type=EntityType.FUNCTION,
            name="lonely_export",
            file="alone.py",
            start_line=1,
            end_line=2,
            metadata={"is_exported": True},
            id_override="batho local project 0.0.0 alone.py/lonely_export#",
        )
        small = InMemoryGraph()
        small.add_entity(isolated)
        assert indexer.is_orphan(small, isolated.id) is False
        indexer.prune_orphan_nodes(small)
        assert small.get_entity(isolated.id) is not None
        indexer.close()
    finally:
        set_active_root(previous_root)
