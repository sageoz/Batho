"""ARCH-EXTR-015 regression: registry contract and extension mapping honesty.

Pins the immutable REGISTRY view, extension-map cleanup, removal of the no-op
auto-discovery surface, the public ext_to_lang() accessor, and content-aware
".h" C-vs-Objective-C detection.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from batho.modules.extraction.submodules.parser_factory import (
    __all__ as parser_factory_all,
)
from batho.modules.extraction.submodules.parser_factory import detector, registry


def test_arch_extr_015_registry_is_immutable_and_honest() -> None:
    assert isinstance(registry.REGISTRY, Mapping)
    with pytest.raises(TypeError):
        registry.REGISTRY[".zz"] = "zig"

    mapping = registry.ext_to_lang()
    assert mapping == registry.REGISTRY
    with pytest.raises(TypeError):
        mapping[".zz"] = "zig"

    assert ".R" not in mapping
    assert ".rdata" not in mapping
    assert ".rds" not in mapping
    assert ".fml" not in mapping
    assert ".fsi" not in mapping
    assert registry.get_language_for_extension(".R") == "r"
    assert registry.get_language_for_extension(".rds") is None
    assert registry.get_language_for_extension(".fml") is None


def test_arch_extr_015_no_op_auto_discovery_removed() -> None:
    assert not hasattr(registry, "_discover_language_modules")
    assert not hasattr(registry, "discover_and_register_all")
    assert "discover_and_register_all" not in parser_factory_all
    assert "get_factory_extractor" not in parser_factory_all
    assert "register_extractor" not in parser_factory_all
    assert "QUERY_REGISTRY" not in parser_factory_all


def test_arch_extr_015_header_c_vs_objc_disambiguation() -> None:
    plain_c = b"int add(int a, int b);\n"
    objc = b"#import <Foundation/Foundation.h>\n@interface Widget\n@end\n"

    assert detector.detect_by_extension(Path("foo.h"), plain_c).language == "c"
    assert detector.detect_by_extension(Path("foo.h"), objc).language == "objectivec"
    assert detector.LanguageDetector().detect(Path("foo.h"), objc).language == "objectivec"
    assert detector.LanguageDetector().detect(Path("foo.h"), plain_c).language == "c"
    assert registry.get_language_for_extension(".h") == "c"
    assert registry.get_extractor(".h") is not None
