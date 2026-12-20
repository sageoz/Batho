"""ARCH-GRAPH-013: deterministic fixpoint for chained package re-exports."""

from __future__ import annotations

from pathlib import Path

from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder import reexports

_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "remediation"
    / "arch_graph_013_reexport_chain"
)


def _file_parts(*, reverse: bool = False) -> dict[str, list[str]]:
    pkg = _FIXTURE / "pkg"
    entries = [
        (str(pkg / "__init__.py"), ["pkg"]),
        (str(pkg / "sub" / "__init__.py"), ["pkg", "sub"]),
    ]
    if reverse:
        entries.reverse()
    return dict(entries)


def _seed_scope() -> tuple[ScopeManager, str, str]:
    sm = ScopeManager()
    foo_id = "batho local project 0.0.0 pkg/sub/leaf.py/foo#"
    leaf_mod_id = "batho local project 0.0.0 pkg/sub/leaf.py/"
    sm.define_symbol("pkg.sub.leaf", leaf_mod_id, "MODULE", is_global=True)
    sm.define_symbol("pkg.sub.leaf.foo", foo_id, "FUNCTION", is_global=True)
    return sm, foo_id, leaf_mod_id


def test_chained_reexports_reach_fixpoint_order_independently() -> None:
    for reverse in (False, True):
        sm, foo_id, _ = _seed_scope()
        added = reexports.register_package_reexports(
            sm, _file_parts(reverse=reverse), root=_FIXTURE
        )
        assert added > 0
        expected = (
            "pkg.sub.foo",
            "pkg.sub.renamed_foo",
            "pkg.foo",
            "pkg.renamed_foo",
        )
        for alias in expected:
            info = sm.resolve_symbol(alias)
            assert info is not None, f"missing transitive re-export alias {alias}"
            assert info.symbol_id == foo_id
            assert getattr(info, "is_ambiguous", False) is False


def test_reexport_fixpoint_is_idempotent() -> None:
    sm, foo_id, _ = _seed_scope()
    parts = _file_parts()
    first = reexports.register_package_reexports(sm, parts, root=_FIXTURE)
    assert first > 0
    second = reexports.register_package_reexports(sm, parts, root=_FIXTURE)
    assert second == 0
    assert sm.resolve_symbol("pkg.foo").symbol_id == foo_id
