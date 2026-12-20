"""tests/modules/graph/test_reconstructor.py — ARCH-GRAPH-027.

Direct coverage for ``FileReconstructor`` interval selection and integrity
diagnostics: disjoint spans must be preserved, gaps/unknown totals must not
be certified as complete, and nested/raw-bytes controls must keep working.
"""

from __future__ import annotations

from batho.core.schemas import Entity, EntityType, FileSnapshot
from batho.modules.graph.reconstructor.reconstructor import FileReconstructor
from batho.utils.hash import compute_bytes_hash


def _entity(
    start: int,
    end: int,
    raw_content: str | None = None,
    raw_bytes: bytes | None = None,
    *,
    name: str = "ent",
    file_path: str = "t.py",
) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=file_path,
        start_line=1,
        end_line=1,
        start_byte=start,
        end_byte=end,
        raw_content=raw_content,
        raw_bytes=raw_bytes,
    )


def test_arch_graph_027_disjoint_gap_preserves_both_intervals_and_reports_gap():
    """Entities covering 0-10 and 20-30 must both reconstruct; the 10-20 gap
    must surface as coverage < 1.0 + warnings, never a silent complete prefix."""
    source = b"0123456789ABCDEFGHIJklmnopqrst"
    assert len(source) == 30
    first = _entity(0, 10, "0123456789", name="first")
    second = _entity(20, 30, "klmnopqrst", name="second")

    result = FileReconstructor().reconstruct_file("gap.py", [first, second])

    assert result.success is True
    assert result.reconstructed_content == "0123456789klmnopqrst"
    assert result.byte_coverage < 1.0
    assert result.warnings, "gapped reconstruction must carry warnings"
    assert any("gap" in warning.lower() for warning in result.warnings), (
        f"expected a gap warning, got {result.warnings}"
    )


def test_arch_graph_027_truncated_prefix_not_certified_complete():
    """Without original content/size/hash, a contiguous 0-10 prefix cannot be
    certified as complete. It must expose an unknown-total warning/status."""
    prefix = _entity(0, 10, "0123456789", name="prefix")

    result = FileReconstructor().reconstruct_file("prefix.py", [prefix])

    assert result.reconstructed_content == "0123456789"
    assert result.warnings, (
        "prefix-only reconstruction reported an unqualified complete success"
    )
    status = getattr(result, "coverage_status", None)
    assert status == "unknown-total" or any(
        ("unknown" in warning.lower() or "upper bound" in warning.lower())
        for warning in result.warnings
    ), f"expected unknown-total qualification, got {status!r} / {result.warnings}"


def test_arch_graph_027_snapshot_file_size_enforces_trailing_gap():
    entity = _entity(0, 10, "0123456789", name="prefix")
    snapshot = FileSnapshot(
        file_path="snap.py",
        file_hash="",
        file_size=30,
        entity_ids=[entity.id],
    )
    result = FileReconstructor().reconstruct_from_snapshot(
        snapshot, {entity.id: entity},
    )
    assert result.reconstructed_content == "0123456789"
    assert result.byte_coverage < 1.0
    assert result.warnings
    assert any(
        "gap" in warning.lower() or "coverage" in warning.lower()
        for warning in result.warnings
    )


def test_arch_graph_027_snapshot_file_size_enforces_leading_gap():
    middle = _entity(10, 20, "abcdefghij", name="middle")
    snapshot = FileSnapshot(
        file_path="snap.py",
        file_hash="",
        file_size=30,
        entity_ids=[middle.id],
    )
    result = FileReconstructor().reconstruct_from_snapshot(
        snapshot, {middle.id: middle},
    )
    assert result.reconstructed_content == "abcdefghij"
    assert round(result.byte_coverage, 4) == round(10 / 30, 4)
    assert any("gap" in warning.lower() for warning in result.warnings)


def test_arch_graph_027_nested_control_round_trips():
    """Nested inner entities are suppressed (not duplicated) while the outer
    entity reconstructs the full file with hash verification intact."""
    data = "0123456789ABCDEFGHIJ"
    outer = _entity(0, 20, data, name="outer")
    inner = _entity(5, 15, data[5:15], name="inner")

    result = FileReconstructor().reconstruct_file(
        "nested.py", [inner, outer], original_content=data,
    )

    assert result.reconstructed_content == data
    assert result.hash_match is True
    assert result.byte_coverage == 1.0
    assert result.warnings == []


def test_arch_graph_027_raw_bytes_only_entity_supported_consistently():
    """raw_bytes-only entities (e.g. invalid UTF-8) must be selected,
    validated, and reconstructed consistently with the concat path."""
    payload = b"\xff\xfeA"
    entity = _entity(0, 3, raw_content=None, raw_bytes=payload, name="raw")

    result = FileReconstructor().reconstruct_file(
        "raw.py", [entity], original_hash=compute_bytes_hash(payload),
    )

    assert result.hash_match is True
    assert result.byte_coverage == 1.0
    assert result.warnings == []
