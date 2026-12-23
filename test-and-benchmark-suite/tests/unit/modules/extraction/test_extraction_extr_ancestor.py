"""Wave 1B regression tests for nearest-ancestor ownership and scaling (ARCH-EXTR-001/002)."""

from __future__ import annotations

from tests.support.paths import FIXTURES_ROOT

import batho.modules.extraction.extractor as extractor_module
from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction.submodules.parser_factory.registry import (
    get_extractor_for_language,
)

_FIXTURES = FIXTURES_ROOT / "extraction" / "python"


def _parse_ancestors():
    source = (_FIXTURES / "ancestors.py").read_bytes()
    return get_extractor_for_language("python").parse_file("ancestors.py", source)


def test_no_docstring_or_bases_bleed() -> None:
    entities, relationships = _parse_ancestors()
    by_name = {
        e.name: e for e in entities if e.type in (EntityType.FUNCTION, EntityType.CLASS)
    }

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

    rationale = [r for r in relationships if r.type == RelationshipType.RATIONALE_FOR]
    assert len(rationale) == 2
    entity_names = {e.id: e.name for e in entities}
    assert {entity_names[r.target_id] for r in rationale} == {"a", "WithBase"}


def _synthetic_source(count: int) -> bytes:
    return "".join(f"def f{i}():\n    return {i}\n\n" for i in range(count)).encode(
        "utf-8"
    )


def test_nearest_ancestor_resolution_passes_do_not_scale_with_declarations(
    monkeypatch,
) -> None:
    original_resolve = extractor_module._NearestAncestorIndex._resolve
    original_nearest_node = extractor_module._nearest_ancestor_node
    resolve_calls = []
    scan_calls = []

    def counting_resolve(self, key, base_key):
        resolve_calls.append((key, base_key))
        return original_resolve(self, key, base_key)

    def counting_nearest_node(nodes, decl_node):
        scan_calls.append((len(nodes), decl_node.id))
        return original_nearest_node(nodes, decl_node)

    monkeypatch.setattr(
        extractor_module._NearestAncestorIndex, "_resolve", counting_resolve
    )
    monkeypatch.setattr(
        extractor_module, "_nearest_ancestor_node", counting_nearest_node
    )
    extractor = get_extractor_for_language("python")

    call_counts = []
    for count in (50, 400):
        resolve_calls.clear()
        entities, _ = extractor.parse_file(
            f"scale_{count}.py", _synthetic_source(count)
        )
        assert len(entities) == count
        call_counts.append(len(resolve_calls))

    assert 0 < call_counts[0] == call_counts[1]
    assert scan_calls == []


def test_nested_same_kind_docstrings_stay_with_owner() -> None:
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
        e.name.rsplit(".", 1)[-1]: e for e in entities if e.type == EntityType.FUNCTION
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
