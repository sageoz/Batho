"""ARCH-EXTR-016 regression: single extractor cache owned by the registry.

Pins removal of the factory shadow cache and its query re-export surface,
config propagation through the registry cache, and byte-identical extraction
between ConfigurableExtractor and the registry path.
"""

from __future__ import annotations

import pytest

from batho.modules.extraction.submodules.parser_factory import __all__ as pf_all
from batho.modules.extraction.submodules.parser_factory import factory, registry
from batho.modules.extraction.submodules.parser_factory._queries import (
    TREE_SITTER_QUERIES,
)

_SOURCE = (
    b"def compute(x: int = 1) -> int:\n"
    b"    return x + 1\n"
)


def test_arch_extr_016_factory_shadow_surface_removed() -> None:
    for name in (
        "_extractor_cache",
        "get_extractor",
        "register_extractor",
        "clear_extractor_cache",
        "QUERY_REGISTRY",
        "list_supported_languages",
        "PYTHON_QUERY",
        "JAVA_QUERY",
        "RUBY_QUERY",
    ):
        assert not hasattr(factory, name), f"factory still exposes {name}"

    for name in (
        "QUERY_REGISTRY",
        "get_factory_extractor",
        "register_extractor",
        "discover_and_register_all",
    ):
        assert name not in pf_all


def test_arch_extr_016_single_instance_cache_and_config_propagation() -> None:
    registry.set_parsing_config({"extract_parameters": True})
    try:
        by_ext = registry.get_extractor(".py")
        by_lang = registry.get_extractor_for_language("python")
        assert by_ext is not None
        assert by_ext is by_lang
        assert by_ext._parsing_config.get("extract_parameters") is True
    finally:
        registry.set_parsing_config({})


def test_arch_extr_016_registry_and_create_extractor_are_byte_identical() -> None:
    query = TREE_SITTER_QUERIES["python"]
    config = {"extract_parameters": True, "extract_type_parameters": True}
    direct = factory.create_extractor("python", query, parsing_config=config)

    registry.set_parsing_config(config)
    try:
        registry_extractor = registry.get_extractor_for_language("python")
        assert registry_extractor is not None
        ents_a, rels_a = direct.parse_file("sample.py", _SOURCE)
        ents_b, rels_b = registry_extractor.parse_file("sample.py", _SOURCE)
    finally:
        registry.set_parsing_config({})

    assert [e.model_dump_json() for e in ents_a] == [
        e.model_dump_json() for e in ents_b
    ]
    assert [r.model_dump_json() for r in rels_a] == [
        r.model_dump_json() for r in rels_b
    ]
