"""ARCH-EXTR-030 regression tests: focused coverage for all seven markup/config extractors.

Includes per-format entity/relationship assertions, malformed-input resilience,
byte-identical golden tests for JSON and TOML, and a dedicated one-poisoned-file
pipeline isolation test.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction import pipeline
from batho.modules.extraction.submodules.languages.css import CSSExtractor
from batho.modules.extraction.submodules.languages.hcl import HCLExtractor
from batho.modules.extraction.submodules.languages.html import HTMLExtractor
from batho.modules.extraction.submodules.languages.json import JSONExtractor
from batho.modules.extraction.submodules.languages.markdown import MarkdownExtractor
from batho.modules.extraction.submodules.languages.toml import TOMLExtractor
from batho.modules.extraction.submodules.languages.yaml import YAMLExtractor

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "extraction" / "markup_config"


def _golden_payload(language: str, filename: str) -> bytes:
    extractor_cls = {
        "json": JSONExtractor,
        "toml": TOMLExtractor,
        "yaml": YAMLExtractor,
        "css": CSSExtractor,
        "html": HTMLExtractor,
        "hcl": HCLExtractor,
        "markdown": MarkdownExtractor,
    }[language]
    extractor = extractor_cls()
    entities, relationships = extractor.parse_file(
        filename, (FIXTURE_DIR / filename).read_bytes()
    )
    payload = {
        "entities": [e.to_dict(view="agent") for e in entities],
        "relationships": [r.to_dict() for r in relationships],
    }
    return (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")


@pytest.mark.parametrize(
    "language,filename,expected_entity_type,expected_rel_type",
    [
        ("json", "sample.json", EntityType.SETTING, RelationshipType.CONTAINS),
        ("toml", "sample.toml", EntityType.SETTING, RelationshipType.CONTAINS),
        ("yaml", "sample.yaml", EntityType.SETTING, RelationshipType.CONTAINS),
        ("css", "sample.css", EntityType.ELEMENT, RelationshipType.CONTAINS),
        ("html", "sample.html", EntityType.ELEMENT, RelationshipType.CONTAINS),
        ("hcl", "sample.hcl", EntityType.SECTION, RelationshipType.CONTAINS),
        ("markdown", "sample.md", EntityType.ELEMENT, RelationshipType.CONTAINS),
    ],
)
def test_arch_extr_030_each_format_extracts_entities_and_relationships(
    language: str,
    filename: str,
    expected_entity_type: EntityType,
    expected_rel_type: RelationshipType,
) -> None:
    golden_bytes = _golden_payload(language, filename)
    payload = json.loads(golden_bytes)
    entity_types = {e["type"] for e in payload["entities"]}
    assert "DOCUMENT" in entity_types
    assert expected_entity_type.name in entity_types
    assert any(
        r["type"] == expected_rel_type.name for r in payload["relationships"]
    )
    # Deterministic: a second parse produces byte-identical output.
    assert _golden_payload(language, filename) == golden_bytes


def test_arch_extr_030_json_golden_byte_identical() -> None:
    actual = _golden_payload("json", "sample.json")
    expected = (FIXTURE_DIR / "sample_json.golden.json").read_bytes()
    assert actual == expected


def test_arch_extr_030_toml_golden_byte_identical() -> None:
    actual = _golden_payload("toml", "sample.toml")
    expected = (FIXTURE_DIR / "sample_toml.golden.json").read_bytes()
    assert actual == expected


@pytest.mark.parametrize(
    "language,payload,filename",
    [
        ("json", b'{"broken": ', "bad.json"),
        ("toml", b"key = [unclosed", "bad.toml"),
        ("yaml", b"a: [unclosed", "bad.yaml"),
        ("css", b"/* unterminated", "bad.css"),
        ("html", b"<div <<<< unclosed", "bad.html"),
        ("hcl", b'resource "broken" {', "bad.tf"),
        ("markdown", b"# bad\xff\xfe", "bad.md"),
    ],
)
def test_arch_extr_030_malformed_inputs_never_raise(
    language: str, payload: bytes, filename: str
) -> None:
    extractor_cls = {
        "json": JSONExtractor,
        "toml": TOMLExtractor,
        "yaml": YAMLExtractor,
        "css": CSSExtractor,
        "html": HTMLExtractor,
        "hcl": HCLExtractor,
        "markdown": MarkdownExtractor,
    }[language]
    entities, relationships = extractor_cls().parse_file(filename, payload)
    assert isinstance(entities, list)
    assert isinstance(relationships, list)


def test_arch_extr_030_one_poisoned_file_is_isolated(tmp_path: Path, monkeypatch) -> None:
    good = tmp_path / "good.json"
    good.write_bytes((FIXTURE_DIR / "sample.json").read_bytes())
    poisoned = tmp_path / "poisoned.json"
    poisoned.write_text('{"a": 1}\n')

    original_parse = JSONExtractor.parse_file

    def _parse(self, filepath, *args, **kwargs):
        if filepath == str(poisoned):
            raise RuntimeError("poisoned extractor")
        return original_parse(self, filepath, *args, **kwargs)

    monkeypatch.setattr(JSONExtractor, "parse_file", _parse)

    results, error_count, audit = pipeline.extract_and_emit_parallel(
        [(good, str(good)), (poisoned, str(poisoned))],
        500,
        {
            "parallel": {"enabled": False},
            "cache": {"enabled": False},
            "root_path": str(tmp_path),
        },
    )
    assert [r[0] for r in results] == [str(good)]
    assert error_count == 1
    assert audit["outcome_counts"]["parse_failed"] == 1
    assert audit["outcome_counts"]["ok"] == 1
