"""Wave 1B regression tests for HCL extraction truth (ARCH-EXTR-020/021)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.submodules.languages.hcl import HCLExtractor

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "extraction" / "hcl"


def _parse(name: str) -> tuple[list[Entity], list[Relationship]]:
    source = (_FIXTURES / name).read_bytes()
    return HCLExtractor().parse_file(name, source)


def _normalize(
    entities: list[Entity], relationships: list[Relationship]
) -> dict[str, Any]:
    names = {e.id: e.name for e in entities}
    return {
        "entities": [
            {
                "type": e.type.name,
                "name": e.name,
                "start_line": e.start_line,
                "end_line": e.end_line,
                "start_byte": e.start_byte,
                "end_byte": e.end_byte,
                "raw_content": e.raw_content,
                "metadata": dict(e.metadata or {}),
            }
            for e in entities
        ],
        "relationships": [
            {
                "type": r.type.name,
                "source": names.get(r.source_id, r.source_id),
                "target": names.get(r.target_id, r.target_id),
                "line": r.metadata.get("line_number"),
                "reference_start_byte": r.reference_start_byte,
                "reference_end_byte": r.reference_end_byte,
                "definition_start_byte": r.definition_start_byte,
                "definition_end_byte": r.definition_end_byte,
            }
            for r in relationships
        ],
    }


def test_arch_extr_020_hcl_unindented_attr_does_not_crash() -> None:
    entities, relationships = _parse("unindented_attr.tf")
    assert entities, "HCL extraction returned no entities"
    names = {e.name for e in entities}
    assert "resource.aws_x.y" in names
    assert "resource.aws_x.y.attr" in names
    assert any(r.type == RelationshipType.CONTAINS for r in relationships)


def test_arch_extr_020_hcl_real_resource_golden() -> None:
    entities, relationships = _parse("aws_resource.tf")
    actual = _normalize(entities, relationships)
    expected = json.loads((_FIXTURES / "aws_resource.golden.json").read_text())
    assert actual == expected


def test_arch_extr_021_hcl_settings_produce_containment_and_lines() -> None:
    entities, relationships = _parse("aws_resource.tf")
    settings = {e.name: e for e in entities if e.type == EntityType.SETTING}
    assert set(settings) == {"resource.aws_x.y.attr", "resource.aws_x.y.ami"}
    assert settings["resource.aws_x.y.attr"].start_line == 2
    assert settings["resource.aws_x.y.ami"].start_line == 3

    by_id = {e.id: e.name for e in entities}
    contains = {
        (by_id[r.source_id], by_id[r.target_id])
        for r in relationships
        if r.type == RelationshipType.CONTAINS
        and r.source_id in by_id
        and r.target_id in by_id
    }
    assert ("resource.aws_x.y", "resource.aws_x.y.attr") in contains
    assert ("resource.aws_x.y", "resource.aws_x.y.ami") in contains

    uses = [r for r in relationships if r.type == RelationshipType.USES]
    assert any(r.target_id == "variable:ami_id" for r in uses)
    var_rel = next(r for r in uses if r.target_id == "variable:ami_id")
    assert var_rel.metadata["line_number"] == 3
    assert var_rel.reference_start_byte == 43
    assert var_rel.reference_end_byte == 53
