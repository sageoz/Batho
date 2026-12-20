"""ARCH-SDK-014 regression: mixed-type canonical sets hash without TypeError."""

from __future__ import annotations

import pytest

from batho_plugin import PluginData
from batho_plugin.fingerprint import canonicalize, data_hash


def test_mixed_type_set_canonicalizes_by_repr_sorted_form() -> None:
    mixed = frozenset({1, "a", None})
    canon = canonicalize(mixed)
    assert isinstance(canon, list)
    assert canon == sorted(canon, key=repr)


def test_data_hash_accepts_mixed_type_sets_without_natural_resort() -> None:
    d1 = PluginData(sets={"mixed": frozenset({1, "a", None})})
    d2 = PluginData(sets={"mixed": frozenset({None, 1, "a"})})
    # Must not raise TypeError sorting int/str/None directly.
    h1 = data_hash(d1)
    h2 = data_hash(d2)
    assert h1 == h2
    assert len(h1) == 64


@pytest.mark.parametrize(
    "items",
    [
        frozenset({1, "1"}),
        frozenset({True, "x", 2.5}),
        frozenset({("a", 1), "a"}),
    ],
)
def test_data_hash_mixed_sets_deterministic(items) -> None:
    assert data_hash(PluginData(sets={"s": items})) == data_hash(
        PluginData(sets={"s": frozenset(items)})
    )
