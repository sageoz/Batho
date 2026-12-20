"""Wave 1B regression tests for nearest-ancestor ownership and scaling (ARCH-EXTR-001/002)."""

from __future__ import annotations

import time
from pathlib import Path

from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction.submodules.parser_factory.registry import get_extractor_for_language

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "extraction" / "python"


def _parse_ancestors():
    source = (_FIXTURES / "ancestors.py").read_bytes()
    return get_extractor_for_language("python").parse_file("ancestors.py", source)


def test_arch_extr_001_no_docstring_or_bases_bleed() -> None:
    entities, relationships = _parse_ancestors()
    by_name = {e.name: e for e in entities if e.type in (EntityType.FUNCTION, EntityType.CLASS)}

    assert "doc of a" in str(by_name["a"].metadata.get("docstring"))
    assert "docstring" not in by_name["b"].metadata
    assert "docstring" not in by_name["c"].metadata

    assert "bases" in by_name["WithBase"].metadata
    assert "doc of WithBase" in str(by_name["WithBase"].metadata.get("docstring"))
    assert "bases" not in by_name["Base"].metadata
    assert "docstring" not in by_name["Base"].metadata
    assert "bases" not in by_name["NoBase"].metadata
    assert "docstring" not in by_name["NoBase"].metadata

    doc_comments = {
        e.name
        for e in entities
        if e.type == EntityType.COMMENT_BLOCK and e.name.endswith("::docstring")
    }
    assert doc_comments == {"a::docstring", "WithBase::docstring"}

    rationale = [
        r for r in relationships if r.type == RelationshipType.RATIONALE_FOR
    ]
    assert len(rationale) == 2
    entity_names = {e.id: e.name for e in entities}
    assert {entity_names[r.target_id] for r in rationale} == {"a", "WithBase"}


def _synthetic_source(count: int) -> bytes:
    return "".join(
        f"def f{i}():\n    return {i}\n\n" for i in range(count)
    ).encode("utf-8")


def test_arch_extr_002_nearest_ancestor_linear_scaling() -> None:
    extractor = get_extractor_for_language("python")
    extractor.parse_file("warmup.py", _synthetic_source(50))

    def best_time(count: int) -> float:
        source = _synthetic_source(count)
        samples = []
        for i in range(3):
            started = time.perf_counter()
            entities, _ = extractor.parse_file(f"scale_{count}_{i}.py", source)
            samples.append(time.perf_counter() - started)
            assert len(entities) == count
        return min(samples)

    t400 = best_time(400)
    t800 = best_time(800)
    assert t800 / t400 < 2.8, f"scaling ratio {t800 / t400:.2f} ({t400:.4f}s → {t800:.4f}s)"


def test_arch_extr_002_nested_same_kind_docstrings_stay_with_owner() -> None:
    source = (
        b"def outer():\n"
        b'    """outer doc"""\n'
        b"    def inner():\n"
        b'        """inner doc"""\n'
        b"        return 1\n"
        b"    return inner\n"
    )
    entities, _ = get_extractor_for_language("python").parse_file("nested.py", source)
    funcs = {
        e.name.rsplit(".", 1)[-1]: e
        for e in entities
        if e.type == EntityType.FUNCTION
    }
    assert "outer doc" in str(funcs["outer"].metadata.get("docstring"))
    assert "inner doc" in str(funcs["inner"].metadata.get("docstring"))
    doc_comments = {
        e.name: e.raw_content
        for e in entities
        if e.type == EntityType.COMMENT_BLOCK and e.name.endswith("::docstring")
    }
    assert len(doc_comments) == 2
    assert sorted(str(v) for v in doc_comments.values()) == [
        '"""inner doc"""',
        '"""outer doc"""',
    ]
