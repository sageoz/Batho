"""Regression: bulk scope registration must register clean qualified names.

ARCH-EXTR-002 performance seam: ``define_global_symbols_qualified_bulk``
amortizes sequential ``define_global_symbol_qualified``, which registers both
the parameter-hashed entity name and its cleaned spelling under every module
variant. Dropping the cleaned qualified spellings makes imports such as
``from utils import helper`` miss the scope table and leave edges unresolved.
"""

from __future__ import annotations

import pytest


def test_extr_scope_bulk_registers_cleaned_qualified_names(tmp_path, monkeypatch):
    from batho.core.config import set_active_root
    from batho.modules.extraction.scope_manager import ScopeManager

    monkeypatch.chdir(tmp_path)
    set_active_root(tmp_path)
    try:
        scope = ScopeManager()
        scope.define_global_symbols_qualified_bulk(
            [
                (
                    "helper_[ef2e96]",
                    "batho local project 0.0.0 utils/helper_[ef2e96]().",
                    "FUNCTION",
                    "utils.py",
                ),
            ]
        )
        assert scope.resolve_symbol("helper") is not None
        qualified = scope.resolve_symbol("utils.helper")
        assert qualified is not None
        assert (
            qualified.symbol_id == "batho local project 0.0.0 utils/helper_[ef2e96]()."
        )
        slash = scope.resolve_symbol("utils/helper")
        assert slash is not None
        assert slash.symbol_id == qualified.symbol_id
    finally:
        set_active_root(None)
