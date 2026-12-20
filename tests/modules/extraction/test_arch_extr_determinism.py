"""Wave 1B regression tests for deterministic extraction output (ARCH-EXTR-003)."""

from __future__ import annotations

import time

from batho.core.schemas import EntityType
from batho.modules.extraction.submodules.parser_factory._queries import PYTHON_QUERY
from batho.modules.extraction.submodules.parser_factory.factory import create_extractor

_SOURCE = (
    b"def f():\n"
    b"    return missing_fn()\n"
    b"\n"
    b"def g():\n"
    b"    return other_missing()\n"
)


def test_arch_extr_003_repeated_extraction_is_byte_identical() -> None:
    first = create_extractor("python", PYTHON_QUERY)
    second = create_extractor("python", PYTHON_QUERY)

    entities_a, rels_a = first.parse_file("determinism.py", _SOURCE)
    time.sleep(0.02)
    entities_b, rels_b = second.parse_file("determinism.py", _SOURCE)

    assert [e.model_dump_json() for e in entities_a] == [
        e.model_dump_json() for e in entities_b
    ]
    assert [r.model_dump_json() for r in rels_a] == [
        r.model_dump_json() for r in rels_b
    ]

    stubs = [
        e
        for e in entities_a
        if e.type == EntityType.EXTERNAL_SYMBOL
        and e.metadata.get("resolution_reason") == "contextual_stub"
    ]
    assert len(stubs) == 2
    for stub in stubs:
        assert "created_at" not in stub.metadata
