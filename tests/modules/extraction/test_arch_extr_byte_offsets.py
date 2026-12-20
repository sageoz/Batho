"""Wave 1B regression tests for UTF-8 byte spans in markup/config extractors (ARCH-EXTR-022)."""

from __future__ import annotations

from pathlib import Path

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.submodules.languages.css import CSSExtractor
from batho.modules.extraction.submodules.languages.hcl import HCLExtractor
from batho.modules.extraction.submodules.languages.html import HTMLExtractor
from batho.modules.extraction.submodules.languages.json import JSONExtractor
from batho.modules.extraction.submodules.languages.markdown import MarkdownExtractor
from batho.modules.extraction.submodules.languages.toml import TOMLExtractor
from batho.modules.extraction.submodules.languages.yaml import YAMLExtractor

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "extraction" / "multibyte"


def _assert_true_spans(source: bytes, entities: list[Entity]) -> None:
    for entity in entities:
        assert 0 <= entity.start_byte <= entity.end_byte <= len(source), entity.name
        expected = source[entity.start_byte : entity.end_byte].decode("utf-8")
        assert entity.raw_content == expected, (
            f"{entity.name}: raw_content={entity.raw_content!r} != slice={expected!r}"
        )


def _byte_offset(text: str, char_offset: int) -> int:
    return len(text[:char_offset].encode("utf-8"))


def test_arch_extr_022_css_multibyte_byte_spans() -> None:
    source = (_FIXTURES / "style.css").read_bytes()
    text = source.decode("utf-8")
    entities, _ = CSSExtractor().parse_file("style.css", source)

    _assert_true_spans(source, entities)

    by_name = {e.name: e for e in entities}
    two = by_name[".two"]
    two_start_char = text.index("}\n.two") + 1
    two_end_char = text.index(".two { color: blue; }") + len(".two { color: blue; }")
    assert two.start_byte == _byte_offset(text, two_start_char)
    assert two.end_byte == _byte_offset(text, two_end_char)
    assert two.start_byte > two_start_char

    for suffix, raw in ((".one.color", "color: red;"), (".two.color", "color: blue;")):
        prop = next(e for e in entities if e.name.endswith(suffix))
        start_char = text.index(raw)
        assert prop.start_byte == _byte_offset(text, start_char)
        assert prop.end_byte == _byte_offset(text, start_char + len(raw))
        assert prop.raw_content == raw


def test_arch_extr_022_html_multibyte_byte_spans() -> None:
    source = (_FIXTURES / "page.html").read_bytes()
    text = source.decode("utf-8")
    entities, _ = HTMLExtractor().parse_file("page.html", source)

    _assert_true_spans(source, entities)

    by_name = {e.name: e for e in entities}
    div = by_name["div"]
    raw = '<div id="x">'
    start_char = text.index(raw)
    assert div.start_byte == _byte_offset(text, start_char)
    assert div.end_byte == _byte_offset(text, start_char + len(raw))
    assert div.start_line == 3
    assert div.raw_content == raw


def test_arch_extr_022_hcl_multibyte_byte_spans() -> None:
    source = (_FIXTURES / "main.tf").read_bytes()
    text = source.decode("utf-8")
    entities, relationships = HCLExtractor().parse_file("main.tf", source)

    _assert_true_spans(source, entities)

    by_name = {e.name: e for e in entities}
    section = by_name["resource.aws_x.y"]
    end_char = text.rindex("}") + 1
    assert section.start_byte == 0
    assert section.end_byte == _byte_offset(text, end_char)
    assert section.raw_content == text[:end_char]

    for name, raw, line in (
        ("resource.aws_x.y.description", 'description = "héllo 世界 🚀"', 2),
        ("resource.aws_x.y.attr", "attr        = var.ami_id", 3),
    ):
        setting = by_name[name]
        start_char = text.index(raw)
        assert setting.start_byte == _byte_offset(text, start_char)
        assert setting.end_byte == _byte_offset(text, start_char + len(raw))
        assert setting.start_line == line
        assert setting.raw_content == raw

    var_ref = next(
        r for r in relationships if r.target_id == "variable:ami_id"
    )
    ref_start_char = text.index("var.ami_id")
    assert var_ref.reference_start_byte == _byte_offset(text, ref_start_char)
    assert var_ref.reference_end_byte == _byte_offset(text, ref_start_char + len("var.ami_id"))
    assert var_ref.metadata["line_number"] == 3


def test_arch_extr_022_markdown_multibyte_byte_spans() -> None:
    source = (_FIXTURES / "README.md").read_bytes()
    text = source.decode("utf-8")
    entities, _ = MarkdownExtractor().parse_file("README.md", source)

    _assert_true_spans(source, entities)

    by_name = {e.name: e for e in entities}
    frontmatter = by_name["frontmatter"]
    fm_end_char = text.index("\n---", 3) + len("\n---")
    assert frontmatter.end_byte == _byte_offset(text, fm_end_char)
    assert frontmatter.raw_content == text[:fm_end_char]

    header = by_name["header_2_Second"]
    header_raw = "## Second"
    start_char = text.index(header_raw)
    assert header.start_byte == _byte_offset(text, start_char)
    assert header.end_byte == _byte_offset(text, start_char + len(header_raw))
    assert header.raw_content == header_raw

    code = next(e for e in entities if e.name == "codeblock_python")
    code_start_char = text.index("```python")
    code_raw = text[code_start_char : text.index("```\n", code_start_char) + 3]
    assert code.start_byte == _byte_offset(text, code_start_char)
    assert code.end_byte == _byte_offset(text, code_start_char + len(code_raw))
    assert code.raw_content == code_raw

    table = next(e for e in entities if e.name == "table")
    table_start_char = text.index("| h | v |")
    assert table.start_byte == _byte_offset(text, table_start_char)
    assert table.raw_content == source[table.start_byte : table.end_byte].decode("utf-8")


def test_arch_extr_022_json_toml_yaml_byte_spans_audit() -> None:
    cases = (
        (JSONExtractor, "data.json"),
        (TOMLExtractor, "config.toml"),
        (YAMLExtractor, "config.yaml"),
    )
    for extractor_cls, name in cases:
        source = (_FIXTURES / name).read_bytes()
        text = source.decode("utf-8")
        entities, _ = extractor_cls().parse_file(name, source)
        assert entities, name
        _assert_true_spans(source, entities)
        for entity in entities:
            assert entity.start_byte == 0
            assert entity.end_byte == len(source)
            assert entity.raw_content == text
        assert any(
            "héllo 世界 🚀" in str(entity.metadata.get("value", ""))
            or any("héllo 世界 🚀" in str(k) for k in entity.metadata)
            or entity.name == "document"
            for entity in entities
        )
        assert any(
            entity.name.endswith("greeting") or entity.name.endswith("title")
            for entity in entities
            if entity.type == EntityType.SETTING
        )
