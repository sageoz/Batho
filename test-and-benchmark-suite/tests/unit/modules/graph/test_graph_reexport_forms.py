"""ARCH-GRAPH-014: advertised re-export forms per language."""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import FIXTURES_ROOT

from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder import reexports

_FIXTURE = (
    FIXTURES_ROOT / "remediation" / "graph_reexports_by_language"
)


def _register(sm: ScopeManager, fpath: Path, parts: list[str]) -> int:
    return reexports.register_package_reexports(sm, {str(fpath): parts}, root=_FIXTURE)


def test_dart_file_relative_export_uses_containing_directory() -> None:
    sm = ScopeManager()
    user_id = "batho local project 0.0.0 lib/src/models.dart/User#"
    sm.define_symbol("lib.src.models", "mod:models", "MODULE", is_global=True)
    sm.define_symbol("lib.src.models.User", user_id, "CLASS", is_global=True)
    added = _register(sm, _FIXTURE / "dart" / "lib" / "pkg.dart", ["lib", "pkg"])
    assert added == 1
    info = sm.resolve_symbol("lib.pkg.User")
    assert info is not None and info.symbol_id == user_id


def test_dart_package_uri_strips_extension_and_resolves_package_file() -> None:
    assert (
        reexports._resolve_spec_module(
            "package:pkg/src/models.dart", ["lib", "uses_pkg"], file_relative=True
        )
        == "models"
    )
    sm = ScopeManager()
    user_id = "batho local project 0.0.0 lib/src/models.dart/User#"
    sm.define_symbol("lib.src.models", "mod:models", "MODULE", is_global=True)
    sm.define_symbol("lib.src.models.User", user_id, "CLASS", is_global=True)
    added = _register(
        sm, _FIXTURE / "dart" / "lib" / "uses_pkg.dart", ["lib", "uses_pkg"]
    )
    assert added == 1
    info = sm.resolve_symbol("lib.uses_pkg.User")
    assert info is not None and info.symbol_id == user_id


def test_zig_relative_import_uses_sibling_module_and_field() -> None:
    sm = ScopeManager()
    math_mod = "batho local project 0.0.0 src/math.zig/"
    add_id = "batho local project 0.0.0 src/math.zig/add#"
    sm.define_symbol("src.math", math_mod, "MODULE", is_global=True)
    sm.define_symbol("src.math.add", add_id, "FUNCTION", is_global=True)
    added = _register(sm, _FIXTURE / "zig" / "src" / "main.zig", ["src", "main"])
    assert added == 2
    mod_info = sm.resolve_symbol("src.main.math")
    assert mod_info is not None and mod_info.symbol_id == math_mod
    add_info = sm.resolve_symbol("src.main.add")
    assert add_info is not None and add_info.symbol_id == add_id


def test_typescript_export_type_braced_form() -> None:
    sm = ScopeManager()
    user_id = "batho local project 0.0.0 pkg/types.ts/User#"
    sm.define_symbol("pkg.types", "mod:types", "MODULE", is_global=True)
    sm.define_symbol("pkg.types.User", user_id, "CLASS", is_global=True)
    added = _register(sm, _FIXTURE / "ts" / "pkg" / "index.ts", ["pkg"])
    assert added == 1
    info = sm.resolve_symbol("pkg.User")
    assert info is not None and info.symbol_id == user_id


def test_haskell_nested_export_list_and_sibling_module_reexport() -> None:
    sm = ScopeManager()
    stack_id = "batho local project 0.0.0 Data/Stack.hs/Thing#"
    sm.define_symbol("Data.Stack", "mod:stack", "MODULE", is_global=True)
    sm.define_symbol("Data.Stack.Thing", stack_id, "CLASS", is_global=True)
    added = _register(sm, _FIXTURE / "hs" / "Data" / "Queue.hs", ["Data", "Queue"])
    assert added == 1
    info = sm.resolve_symbol("Data.Queue.Thing")
    assert info is not None and info.symbol_id == stack_id
