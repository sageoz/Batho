"""ARCH-EXTR-010 regression: extraction small-module contract conformance.

Pins the contract census fixes: frozen value objects, runtime-resolvable
type hints on ScopeManager, module-level compiled fallback regexes, coherent
package facade exports, and removal of the orphaned FileSymbolTable IR.
"""

from __future__ import annotations

import ast
import dataclasses
import typing
from pathlib import Path

import batho.modules.extraction as extraction
from batho.modules.extraction import extraction_result, fallback_parser
from batho.modules.extraction.scope_manager import ScopeManager

_EXTRACTION_DIR = Path(extraction.__file__).resolve().parent

_SMALL_MODULES = (
    "__init__.py",
    "extraction_result.py",
    "fallback_parser.py",
    "scope_manager.py",
    "ast_cache.py",
    "package_roots.py",
    "extractor.py",
    "pipeline.py",
)


def test_arch_extr_010_value_objects_are_frozen() -> None:
    for cls in (
        extraction_result.ExtractionError,
        extraction_result.ExtractionResult,
    ):
        assert dataclasses.is_dataclass(cls)
        assert cls.__dataclass_params__.frozen


def test_arch_extr_010_scope_manager_type_hints_resolve() -> None:
    for method in (
        ScopeManager.resolve_symbol,
        ScopeManager.resolve_symbol_candidates,
        ScopeManager.get_global_symbols,
        ScopeManager.load_global_symbols,
    ):
        hints = typing.get_type_hints(method)
        assert isinstance(hints, dict)


def test_arch_extr_010_fallback_patterns_are_module_compiled() -> None:
    pattern_names = [
        name for name in vars(fallback_parser) if name.endswith("_PATTERN")
    ]
    assert len(pattern_names) >= 4


def test_arch_extr_010_facade_matches_consumption_and_orphan_ir_removed() -> None:
    assert "AstCache" in extraction.__all__
    assert "FallbackParser" in extraction.__all__
    assert "ExtractionResult" in extraction.__all__
    assert "ExtractionError" in extraction.__all__
    assert "ExtractionStatus" in extraction.__all__
    assert extraction.AstCache is not None
    assert extraction.FallbackParser is fallback_parser.FallbackParser

    assert "FileSymbolTable" not in extraction.__all__
    assert "SymbolDefinition" not in extraction.__all__
    assert "ImportStatement" not in extraction.__all__
    assert not (_EXTRACTION_DIR / "symbol_table.py").exists()
    assert not hasattr(ScopeManager, "_resolve_global_flat")


def test_arch_extr_010_owned_small_modules_have_contract_headers() -> None:
    problems: list[str] = []
    for filename in _SMALL_MODULES:
        path = _EXTRACTION_DIR / filename
        tree = ast.parse(path.read_text(encoding="utf-8"))
        doc = ast.get_docstring(tree) or ""
        expected_title = f"batho/modules/extraction/{filename}"
        if not doc.startswith(expected_title):
            problems.append(f"{filename}: docstring must start with {expected_title!r}")
        has_future = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        if not has_future:
            problems.append(f"{filename}: missing future annotations import")
    assert not problems, "contract header violations:\n" + "\n".join(problems)
