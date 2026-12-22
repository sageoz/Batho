"""tests/unit/modules/enrich/test_enrich_stratified_samples.py.

Gap samples must represent the population they summarize: first-k-in-
iteration-order sampling surfaced whatever clumped first in extraction
order — for stub populations the exotic minority tail (8/8 npm samples
against a 98%-first-party population misdirected a refinement session).
stratified_sample_ids allocates slots proportionally across strata with
deterministic tie-breaks.
"""

from __future__ import annotations

from types import SimpleNamespace

from batho.modules.enrich.gap_report import stratified_sample_ids, stub_class_key


def _ent(eid: str, name: str = "") -> SimpleNamespace:
    return SimpleNamespace(id=eid, name=name)


def test_proportional_representation_minority_not_overrepresented() -> None:
    # The session-4 population shape: 98% first-party-shaped, 2% exotic —
    # with the exotic tail clumped first in iteration order.
    ents = []
    for cls, n in (("npm-tail", 11), ("batho", 4196), ("self", 467), ("db", 291)):
        ents.extend(_ent(f"{cls}::{i:04d}", name=cls) for i in range(n))

    samples = stratified_sample_ids(ents, lambda e: e.id.split("::")[0], 8)
    strata = [s.split("::")[0] for s in samples]

    # npm-tail is 11/4965 = 0.2% of the population: it must NOT fill the
    # sample set. Proportional allocation gives it at most one remainder slot.
    assert strata.count("npm-tail") <= 1
    # the dominant class must dominate the samples
    assert strata.count("batho") >= 5
    assert len(samples) == 8


def test_first_k_order_would_have_lied() -> None:
    # pins the regression: under first-k sampling the same population yields
    # 8/8 exotic samples — the exact misreading this fix exists to prevent.
    ents = [
        _ent(f"npm::{i:04d}") for i in range(11)
    ] + [_ent(f"batho::{i:04d}") for i in range(4196)]
    first_k = [e.id for e in ents[:8]]
    assert all(s.startswith("npm::") for s in first_k)

    samples = stratified_sample_ids(ents, lambda e: e.id.split("::")[0], 8)
    assert sum(1 for s in samples if s.startswith("batho::")) >= 7


def test_determinism_byte_identical() -> None:
    ents = []
    for cls, n in (("a", 100), ("b", 50), ("c", 25), ("d", 3)):
        ents.extend(_ent(f"{cls}::{i:04d}") for i in range(n))
    first = stratified_sample_ids(ents, lambda e: e.id.split("::")[0], 8)
    second = stratified_sample_ids(
        list(reversed(ents)), lambda e: e.id.split("::")[0], 8
    )
    assert first == second
    assert first == stratified_sample_ids(ents, lambda e: e.id.split("::")[0], 8)


def test_small_population_returns_all_sorted() -> None:
    ents = [_ent("z::1"), _ent("a::1"), _ent("m::1")]
    assert stratified_sample_ids(ents, lambda e: "x", 8) == ["a::1", "m::1", "z::1"]


def test_single_stratum_takes_all_slots() -> None:
    ents = [_ent(f"a::{i:04d}") for i in range(50)]
    samples = stratified_sample_ids(ents, lambda e: "only", 5)
    assert len(samples) == 5
    assert samples == sorted(samples)


def test_tiny_stratum_gets_remainder_visibility() -> None:
    # a 1-member stratum in a large population deserves occasional visibility
    # via remainder allocation, but never dominates
    ents = [_ent(f"big::{i:04d}") for i in range(1000)]
    ents.append(_ent("tiny::0000"))
    samples = stratified_sample_ids(ents, lambda e: e.id.split("::")[0], 8)
    assert len(samples) == 8
    assert sum(1 for s in samples if s.startswith("big::")) >= 7


def test_zero_or_negative_k_is_empty() -> None:
    ents = [_ent("a::0")]
    assert stratified_sample_ids(ents, lambda e: "x", 0) == []
    assert stratified_sample_ids([], lambda e: "x", 5) == []


def test_stub_class_key_shapes() -> None:
    assert stub_class_key(_ent("x", "batho.core.schemas")) == "batho"
    assert stub_class_key(_ent("x", "self.logger.warning")) == "self"
    assert stub_class_key(_ent("x", "./styles.module.css")) == "<relative>"
    assert stub_class_key(_ent("x", "prism-react-renderer")) == "prism-react-renderer"
    assert stub_class_key(_ent("x", "")) == ""
    assert stub_class_key(_ent("x", None)) == ""
