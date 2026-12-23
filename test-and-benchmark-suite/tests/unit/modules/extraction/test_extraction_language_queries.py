"""ARCH-EXTR-023/024/025/026/027/028/029/031 regression tests for languages."""

from __future__ import annotations

import inspect
import time
from pathlib import Path

from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction.submodules.languages import (
    _structured,
    css,
    hcl,
    html,
)
from batho.modules.extraction.submodules.languages import json as json_mod
from batho.modules.extraction.submodules.languages import (
    markdown,
)
from batho.modules.extraction.submodules.languages import toml as toml_mod
from batho.modules.extraction.submodules.languages import yaml as yaml_mod
from batho.modules.extraction.submodules.parser_factory.registry import (
    get_extractor_for_language,
)


def _parse(language: str, source: str | bytes, filepath: str):
    extractor = get_extractor_for_language(language)
    assert extractor is not None
    data = source if isinstance(source, bytes) else source.encode("utf-8")
    return extractor.parse_file(filepath, data)


def test_singletons_hold_no_per_file_state() -> None:
    _parse("css", ".a { color: red; }\n", "/tmp/state.css")
    _parse("hcl", 'resource "a" "b" { x = 1 }\n', "/tmp/state.tf")
    _parse("html", "<div>x</div>\n", "/tmp/state.html")
    for language in ("css", "hcl", "html"):
        extractor = get_extractor_for_language(language)
        assert extractor is not None
        for attr in ("_rule_entities", "_block_entities", "_entity_ids"):
            assert not hasattr(extractor, attr)


def test_structured_methods_live_on_shared_mixin() -> None:
    for cls in (
        json_mod.JSONExtractor,
        toml_mod.TOMLExtractor,
        yaml_mod.YAMLExtractor,
    ):
        assert issubclass(cls, _structured.StructuredDataExtractorMixin)
        for method in ("_process_value", "_serialize_value", "_extract_references"):
            assert method not in cls.__dict__
    assert "def _process_value" in inspect.getsource(
        _structured.StructuredDataExtractorMixin
    )


def test_css_duplicates_nesting_media_and_comments() -> None:
    source = (
        "/* comment */\n"
        ".a { color: red; }\n"
        ".a { color: blue; }\n"
        ".parent { margin: 0; .child { padding: 1px; } }\n"
        "@media screen { .b { display: block; } }\n"
    )
    entities, relationships = _parse("css", source, "/tmp/dup.css")
    by_id = {e.id: e for e in entities}
    rules = [e for e in entities if e.type == EntityType.ELEMENT]
    assert all("/*" not in (e.metadata.get("selector") or "") for e in rules)
    assert [e.name for e in rules].count(".a") == 2
    assert {e.name for e in rules} >= {".parent", ".child", "@media", ".b"}

    contains = [
        (by_id[r.source_id].name, by_id[r.target_id].name)
        for r in relationships
        if r.type == RelationshipType.CONTAINS
    ]
    assert contains.count((".a", ".a.color")) == 2
    assert contains.count(("document", ".a")) == 2
    assert (".parent", ".parent.margin") in contains
    assert (".child", ".child.padding") in contains
    assert ("document", "@media") in contains
    assert (".b", ".b.display") in contains

    # Comments inside strings are preserved; unclosed braces do not crash.
    string_rule = '.x { content: "/* not comment */"; }\n'
    ents, _ = _parse("css", string_rule, "/tmp/string.css")
    assert any(
        e.metadata.get("property_value") == '"/* not comment */"'
        for e in ents
        if e.type == EntityType.SETTING
    )
    unclosed, _ = _parse("css", ".unclosed { color: red;", "/tmp/unclosed.css")
    assert any(e.name == ".unclosed" for e in unclosed)


def test_yaml_multi_document_and_single_list_handling() -> None:
    entities, relationships = _parse(
        "yaml", "---\na: 1\n---\nb: 2\n", "/tmp/multi.yaml"
    )
    names = [e.name for e in entities]
    assert "document_0" in names
    assert "document_1" in names
    assert "document_0.a" in names
    assert "document_1.b" in names
    doc = next(e for e in entities if e.type == EntityType.DOCUMENT)
    assert doc.metadata["document_count"] == 2

    single_list, _ = _parse("yaml", "- a\n- b\n", "/tmp/list.yaml")
    list_names = [e.name for e in single_list]
    assert "root" in list_names
    assert not any(name.startswith("document_0") for name in list_names)
    root_section = next(e for e in single_list if e.name == "root")
    assert root_section.metadata["value_type"] == "sequence"


def test_markup_hygiene(monkeypatch) -> None:
    # HTML reuses module-level _TAG_PATTERN (no per-call re.compile in method).
    assert "re.compile(" not in inspect.getsource(html.HTMLExtractor._extract_elements)

    # HTML boolean attributes preserved.
    html_entities, _ = _parse(
        "html",
        '<input disabled><div id="x" class="y" data-v=z>t</div>',
        "/tmp/attrs.html",
    )
    input_entity = next(e for e in html_entities if e.name == "input")
    assert input_entity.metadata["attributes"] == {"disabled": ""}
    div_entity = next(e for e in html_entities if e.name == "div")
    assert div_entity.metadata["attributes"] == {
        "id": "x",
        "class": "y",
        "data-v": "z",
    }

    # Markdown images are not double-counted as external links.
    _, md_rels = _parse(
        "markdown",
        "![alt](https://example.com/a.png)\n[link](https://example.com/b)\n",
        "/tmp/links.md",
    )
    link_targets = [r.target_id for r in md_rels if r.type == RelationshipType.LINKS_TO]
    assert "image:https://example.com/a.png" in link_targets
    assert "external:https://example.com/a.png" not in link_targets
    assert "external:https://example.com/b" in link_targets
    assert len(link_targets) == 2

    # UnicodeDecodeError in reference extraction is logged, never silently passed.
    for module, language in (
        (css, "css"),
        (html, "html"),
        (hcl, "hcl"),
        (markdown, "markdown"),
    ):
        extractor = get_extractor_for_language(language)
        assert extractor is not None
        assert len(extractor._extract_references(b"\xff\xfe", "/tmp/bad", [])) == 0
        source = inspect.getsource(module)
        assert "except UnicodeDecodeError:\n            pass" not in source

    # tomli fallback and line_offset parameter removed.
    assert "tomli" not in inspect.getsource(toml_mod)
    assert (
        "line_offset"
        not in inspect.signature(json_mod.JSONExtractor._process_value).parameters
    )

    # Whole-file span decode/hash memoized once per file across entities.
    from batho.modules.extraction import extractor as extractor_mod

    calls = []
    original_hash = extractor_mod.compute_bytes_hash

    def _counting_hash(data: bytes) -> str:
        calls.append(len(data))
        return original_hash(data)

    monkeypatch.setattr(extractor_mod, "compute_bytes_hash", _counting_hash)
    json_extractor = get_extractor_for_language("json")
    assert json_extractor is not None
    json_extractor.parse_file(
        "/tmp/memo.json",
        b'{"a": 1, "b": {"c": 2}, "d": [1, 2]}',
    )
    assert len(calls) == 1

    # Markdown table regex stays linear on pathological pipe-heavy input.
    header = "|" + "x" * 20000 + "\n"
    separator = "|---|\n"
    rows = ("|" + "y" * 20000 + "|\n") * 5
    start = time.perf_counter()
    markdown._TABLE_PATTERN.findall(header + separator + rows)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0
