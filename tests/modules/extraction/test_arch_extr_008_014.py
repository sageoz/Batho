"""ARCH-EXTR-008 / ARCH-EXTR-014 regression tests."""

from __future__ import annotations

from pathlib import Path

from batho.modules.extraction import package_roots
from batho.modules.extraction.scope_manager import ScopeManager


def test_arch_extr_008_iter_global_symbols_snapshot_safe() -> None:
    manager = ScopeManager()
    manager.define_symbol("pkg.mod.alpha", "id-alpha", "FUNCTION", is_global=True)
    manager.define_symbol("pkg.mod.beta", "id-beta", "FUNCTION", is_global=True)

    seen = []
    for name, info in manager.iter_global_symbols(prefix="pkg.mod."):
        seen.append((name, info.symbol_id))
        manager.define_symbol(
            "other.pkg.gamma", "id-gamma", "FUNCTION", is_global=True
        )
        manager.define_symbol(
            "pkg.mod.delta", "id-delta", "FUNCTION", is_global=True
        )
    assert [name for name, _ in seen] == ["pkg.mod.alpha", "pkg.mod.beta"]
    assert [name for name, _ in manager.iter_global_symbols(prefix="pkg.mod.")] == [
        "pkg.mod.alpha",
        "pkg.mod.beta",
        "pkg.mod.delta",
    ]


def test_arch_extr_014_malformed_go_mod_does_not_escape_manifest_isolation(
    tmp_path: Path,
) -> None:
    package_roots.reset_caches()
    (tmp_path / "go.mod").write_text("module \n")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.setuptools.package-dir]\n"" = "src"\n'
    )
    roots, aliases = package_roots.manifest_roots_and_aliases(tmp_path)
    assert ("src",) in roots
    assert aliases == []

    (tmp_path / "go.mod").write_text("module\n")
    package_roots.reset_caches()
    roots, _ = package_roots.manifest_roots_and_aliases(tmp_path)
    assert ("src",) in roots
    package_roots.reset_caches()
