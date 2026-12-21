"""ARCH-EXTR-006 / ARCH-EXTR-007 regression tests for AstCache.

Covers corrupt-entry recovery, unknown relationship-type handling, bounded
per-path storage under variant churn, manifest-free writes, is_stale honesty,
and the GC manifest watcher/deletion paths.
"""

from __future__ import annotations

import msgpack
import pytest
from pathlib import Path

from batho.core.schemas import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
)
from batho.modules.extraction import ast_cache as ast_cache_mod
from batho.modules.extraction.ast_cache import AstCache


def _entity(name: str = "f", file_path: str = "a.py") -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=file_path,
        start_line=1,
        end_line=2,
        metadata={},
    )


def _rel(source: str = "e1", target: str = "e2") -> Relationship:
    return Relationship(
        source_id=source,
        target_id=target,
        type=RelationshipType.CALLS,
    )


def test_arch_extr_006_corrupt_entry_recovers_and_deletes(tmp_path: Path, monkeypatch) -> None:
    cache = AstCache(tmp_path)
    file_path = "src/a.py"
    cache.set_ast(
        file_path, "h1", "v1", [_entity(file_path=file_path)], [_rel()], 1.0, 10
    )
    key = cache._compute_key(file_path, "h1", "v1")
    cache_file = cache.ast_dir / f"{key}.msgpack"
    cache_file.write_bytes(b"not-msgpack-garbage")

    warnings: list[tuple[str, dict]] = []
    original_warning = ast_cache_mod.logger.warning

    def _capture(event: str, **kwargs):
        warnings.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(ast_cache_mod.logger, "warning", _capture)

    assert cache.get_ast(file_path, "h1", "v1") is None
    assert not cache_file.exists()
    assert any(event == "ast_cache_corrupt_entry" for event, _ in warnings)

    cache.set_ast(
        file_path, "h1", "v1", [_entity(file_path=file_path)], [_rel()], 1.0, 10
    )
    assert cache.get_ast(file_path, "h1", "v1") is not None


def test_arch_extr_006_corrupt_entity_schema_recovers(tmp_path: Path) -> None:
    cache = AstCache(tmp_path)
    file_path = "src/b.py"
    cache.set_ast(
        file_path, "h1", None, [_entity(file_path=file_path)], [_rel()], 1.0, 10
    )
    key = cache._compute_key(file_path, "h1", "")
    cache_file = cache.ast_dir / f"{key}.msgpack"
    raw = msgpack.unpackb(cache_file.read_bytes())
    raw["entities"][0]["type"] = "NOT_A_TYPE"
    cache_file.write_bytes(msgpack.packb(raw))

    assert cache.get_ast(file_path, "h1") is None
    assert not cache_file.exists()


def test_arch_extr_006_unknown_relationship_type_skipped_with_warning(
    tmp_path: Path, monkeypatch
) -> None:
    cache = AstCache(tmp_path)
    file_path = "src/c.py"
    good_rel = _rel()
    cache.set_ast(
        file_path, "h1", None, [_entity(file_path=file_path)], [good_rel], 1.0, 10
    )
    key = cache._compute_key(file_path, "h1", "")
    cache_file = cache.ast_dir / f"{key}.msgpack"
    raw = msgpack.unpackb(cache_file.read_bytes())
    raw["relationships"].append(
        {
            "source_id": "s",
            "target_id": "t",
            "type": "BOGUS_TYPE",
            "confidence": 1.0,
            "metadata": {},
        }
    )
    cache_file.write_bytes(msgpack.packb(raw))

    warnings: list[tuple[str, dict]] = []
    original_warning = ast_cache_mod.logger.warning

    def _capture(event: str, **kwargs):
        warnings.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(ast_cache_mod.logger, "warning", _capture)

    result = cache.get_ast(file_path, "h1")
    assert result is not None
    entities, relationships = result
    assert len(entities) == 1
    assert len(relationships) == 1
    assert any(
        event == "ast_cache_relationship_types_skipped"
        and kwargs.get("unknown_type_count") == 1
        for event, kwargs in warnings
    )


def test_arch_extr_007_hot_path_no_manifest_and_variant_churn_bounded(
    tmp_path: Path,
) -> None:
    cache = AstCache(tmp_path)
    file_path = "src/variant.py"
    for index in range(6):
        cache.set_ast(
            file_path,
            f"hash-{index}",
            f"variant-{index}",
            [_entity(file_path=file_path)],
            [_rel()],
            1.0,
            10,
        )
    assert not (tmp_path / "ast_manifests.idx").exists()
    files = list(cache.ast_dir.glob("*.msgpack"))
    assert len(files) == 1

    assert cache.get_ast(file_path, "hash-5", "variant-5") is not None
    assert cache.get_ast(file_path, "hash-5", "variant-4") is None
    assert cache.get_ast(file_path, "hash-4", "variant-5") is None
    assert cache.is_stale(file_path, "hash-5") is False
    assert cache.is_stale(file_path, "hash-4") is True
    assert cache.is_stale("src/missing.py", "any") is True


def test_arch_extr_007_manifest_helpers_lazy_gc(tmp_path: Path) -> None:
    cache = AstCache(tmp_path)
    for name in ("a.py", "pkg/b.py", "pkg/c.py"):
        cache.set_ast(
            name, "h", "v", [_entity(file_path=name)], [_rel()], 1.0, 10
        )
    assert not (tmp_path / "ast_manifests.idx").exists()

    manifest = cache._load_manifest_for_gc()
    assert set(manifest) == {"a.py", "pkg/b.py", "pkg/c.py"}
    assert cache.delete_by_path_prefix("pkg/") == 2
    assert cache.get_ast("pkg/b.py", "h", "v") is None
    assert cache.get_ast("a.py", "h", "v") is not None
    assert cache.delete_ast("a.py") == 1
    assert cache.clear() == 0
