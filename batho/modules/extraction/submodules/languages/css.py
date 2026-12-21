"""
batho/modules/extraction/submodules/languages/css.py — CSS MarkupConfigExtractor subclass.

Extracts:
  - ELEMENT: CSS rules (selectors)
  - SETTING: CSS properties (key-value pairs)
  - Relationships: CONTAINS (document → rules, rule → properties)

CSS structure:
  - Rules: selector { properties } → ELEMENT
  - Properties: property: value; → SETTING
  - At-rules: @media, @supports, @keyframes → ELEMENT (nested rules included)
  - Nested rules: SCSS/SASS style nested blocks
"""

from __future__ import annotations

import re
from typing import Any

from batho.modules.extraction.extractor import (
    MarkupConfigExtractor,
    build_char_to_byte_offsets,
    make_line_resolver,
)
from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType, SymbolRole

_PROPERTY_PATTERN = re.compile(r"([a-zA-Z\-]+)\s*:\s*([^;]+);")
_PROPERTY_COUNT_PATTERN = re.compile(r"([a-zA-Z\-]+)\s*:")
_IMPORT_PATTERN = re.compile(
    r'@import\s+(?:url\()?["\']?([^"\')]+)["\']?\)?',
    re.IGNORECASE,
)


def _mask_block_comments(content: str) -> str:
    """Replace ``/* ... */`` with spaces, preserving offsets and newlines."""
    chars = list(content)
    i = 0
    n = len(content)
    quote = ""
    while i < n:
        ch = content[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            j = i + 2
            while j < n - 1 and not (content[j] == "*" and content[j + 1] == "/"):
                j += 1
            end = j + 2 if j < n - 1 else n
            for k in range(i, end):
                if chars[k] not in ("\n", "\r"):
                    chars[k] = " "
            i = end
            continue
        i += 1
    return "".join(chars)


def _skip_string(text: str, quote_index: int, limit: int) -> int:
    quote = text[quote_index]
    i = quote_index + 1
    while i < limit:
        ch = text[i]
        if ch == "\\" and i + 1 < limit:
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return limit


def _find_matching_brace(text: str, open_index: int, limit: int) -> int:
    depth = 1
    i = open_index + 1
    while i < limit:
        ch = text[i]
        if ch in ('"', "'"):
            i = _skip_string(text, i, limit)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return limit


def _parse_blocks(
    text: str,
    start: int,
    end: int,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    prelude_start = start
    i = start
    while i < end:
        ch = text[i]
        if ch in ('"', "'"):
            i = _skip_string(text, i, end)
            continue
        if ch == "{":
            close = _find_matching_brace(text, i, end)
            children = _parse_blocks(text, i + 1, close)
            block_end = min(close + 1, end)
            child_spans = [(child["start"], child["end"]) for child in children]
            segments: list[tuple[int, int]] = []
            cursor = i + 1
            for child_start, child_end in child_spans:
                if child_start > cursor:
                    segments.append((cursor, min(child_start, close)))
                cursor = max(cursor, child_end)
            if cursor < close:
                segments.append((cursor, close))
            blocks.append(
                {
                    "start": prelude_start,
                    "end": block_end,
                    "brace_open": i,
                    "brace_close": close,
                    "selector": text[prelude_start:i].strip(),
                    "children": children,
                    "decl_segments": segments,
                }
            )
            i = close + 1
            prelude_start = i
            continue
        if ch in (";", "}"):
            prelude_start = i + 1
        i += 1
    return blocks


def _flatten_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flattened: list[dict[str, Any]] = []
    for block in blocks:
        flattened.append(block)
        flattened.extend(_flatten_blocks(block["children"]))
    return flattened


class CSSExtractor(MarkupConfigExtractor):
    """Extractor for CSS, SCSS, SASS, and LESS files."""

    def __init__(self, parsing_config: dict[str, Any] | None = None) -> None:
        super().__init__("css", parsing_config)

    def _extract_elements(
        self,
        source: bytes,
        filepath: str,
    ) -> list[Entity]:
        """Extract elements from CSS content."""
        entities: list[Entity] = []

        try:
            content = source.decode("utf-8")
            masked = _mask_block_comments(content)
            byte_offsets = build_char_to_byte_offsets(content)
            get_line_from_offset = make_line_resolver(content)

            rule_count = 0
            for block in _flatten_blocks(_parse_blocks(masked, 0, len(masked))):
                selector = block["selector"]
                if not selector:
                    continue

                start_char = block["start"]
                end_char = block["end"]
                start_byte = byte_offsets[start_char]
                end_byte = byte_offsets[end_char]
                start_line = get_line_from_offset(start_char)
                end_line = get_line_from_offset(end_char)

                if selector.startswith("@"):
                    rule_type = "at-rule"
                    name = selector.split()[0] if " " in selector else selector
                else:
                    rule_type = "rule"
                    name = selector.split(",")[0].strip()

                top_level_text = "\n".join(
                    masked[seg_start:seg_end]
                    for seg_start, seg_end in block["decl_segments"]
                )
                rule_entity = self._create_entity(
                    entity_type=EntityType.ELEMENT,
                    name=name,
                    filepath=filepath,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    metadata={
                        "language": "css",
                        "rule_type": rule_type,
                        "selector": selector,
                        "property_count": self._count_properties(top_level_text),
                    },
                )
                entities.append(rule_entity)
                rule_count += 1

                for seg_start, seg_end in block["decl_segments"]:
                    segment = masked[seg_start:seg_end]
                    for prop_match in _PROPERTY_PATTERN.finditer(segment):
                        prop_name = prop_match.group(1).strip()
                        prop_value = prop_match.group(2).strip()
                        prop_start_char = seg_start + prop_match.start()
                        prop_end_char = seg_start + prop_match.end()
                        prop_start_byte = byte_offsets[prop_start_char]
                        prop_end_byte = byte_offsets[prop_end_char]
                        prop_start_line = get_line_from_offset(prop_start_char)
                        prop_end_line = get_line_from_offset(prop_end_char)
                        entities.append(
                            self._create_entity(
                                entity_type=EntityType.SETTING,
                                name=f"{name}.{prop_name}",
                                filepath=filepath,
                                start_line=prop_start_line,
                                end_line=prop_end_line,
                                start_byte=prop_start_byte,
                                end_byte=prop_end_byte,
                                metadata={
                                    "language": "css",
                                    "property_name": prop_name,
                                    "property_value": prop_value,
                                },
                            )
                        )

            if entities:
                doc_entity = self._create_entity(
                    entity_type=EntityType.DOCUMENT,
                    name="document",
                    filepath=filepath,
                    start_line=1,
                    end_line=len(content.split("\n")),
                    start_byte=0,
                    end_byte=len(source),
                    metadata={
                        "language": "css",
                        "rule_count": rule_count,
                    },
                )
                entities.insert(0, doc_entity)

        except UnicodeDecodeError as e:
            self.logger.debug(
                "css_decode_error",
                filepath=filepath,
                error=str(e),
            )

        return entities

    def _count_properties(self, properties_block: str) -> int:
        """Count the number of properties in a CSS block."""
        if not properties_block:
            return 0
        return len(_PROPERTY_COUNT_PATTERN.findall(properties_block))

    def _extract_references(
        self,
        source: bytes,
        filepath: str,
        entities: list[Entity],
    ) -> list[Relationship]:
        """Extract relationships from CSS content."""
        relationships: list[Relationship] = []

        try:
            content = source.decode("utf-8")
            masked = _mask_block_comments(content)
            byte_offsets = build_char_to_byte_offsets(content)
            get_line_from_offset = make_line_resolver(content)

            elements = [e for e in entities if e.type == EntityType.ELEMENT]
            settings = [e for e in entities if e.type == EntityType.SETTING]
            doc = next(
                (e for e in entities if e.type == EntityType.DOCUMENT), None
            )

            if doc:
                for element in elements:
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=element.id,
                            rel_type=RelationshipType.CONTAINS,
                            line=element.start_line,
                            definition_start_byte=element.start_byte,
                            definition_end_byte=element.end_byte,
                        )
                    )

            for setting in settings:
                container = None
                container_span: tuple[int, int] | None = None
                for element in elements:
                    if (
                        element.start_byte <= setting.start_byte
                        and setting.end_byte <= element.end_byte
                    ):
                        span = (
                            element.end_byte - element.start_byte,
                            element.start_byte,
                        )
                        if container_span is None or span < container_span:
                            container = element
                            container_span = span
                if container is not None:
                    relationships.append(
                        self._create_relationship(
                            source_id=container.id,
                            target_id=setting.id,
                            rel_type=RelationshipType.CONTAINS,
                            line=setting.start_line,
                            definition_start_byte=setting.start_byte,
                            definition_end_byte=setting.end_byte,
                        )
                    )

            for match in _IMPORT_PATTERN.finditer(masked):
                imported = match.group(1)
                line_no = get_line_from_offset(match.start())
                ref_start = byte_offsets[match.start()]
                ref_end = byte_offsets[match.end()]
                if doc:
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=f"import:{imported}",
                            rel_type=RelationshipType.IMPORTS,
                            line=line_no,
                            reference_start_byte=ref_start,
                            reference_end_byte=ref_end,
                            roles=SymbolRole.Import,
                        )
                    )

        except UnicodeDecodeError as e:
            self.logger.debug(
                "css_references_decode_error",
                filepath=filepath,
                error=str(e),
            )

        return relationships
