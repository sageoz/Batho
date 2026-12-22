"""
batho/modules/extraction/submodules/languages/json.py — JSON MarkupConfigExtractor subclass.

Extracts:
  - SETTING: Key-value pairs from JSON objects
  - SECTION: Nested objects/arrays as sections
  - Relationships: CONTAINS (nested structures)

JSON structure:
  - Objects: {} containing key-value pairs → SECTION
  - Arrays: [] containing values → SECTION (indexed)
  - Key-value pairs: "key": value → SETTING

Structured-format entities carry placeholder whole-file byte spans
(start_byte=0, end_byte=len(source)) by design; MarkupConfigExtractor memoizes
the shared slice/hash once per parse.
"""

from __future__ import annotations

import json
import re
from typing import Any

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.extractor import MarkupConfigExtractor
from batho.modules.extraction.submodules.languages._structured import (
    StructuredDataExtractorMixin,
)

_JSONC_STRING_ESCAPES = re.compile(r"\\.")


def _strip_jsonc(content: str) -> str:
    """Best-effort conversion of JSONC (JSON with comments) to strict JSON.

    Removes ``//`` and ``/* */`` comments and trailing commas. String literals
    are respected: comment markers inside them are preserved. Anything the
    scanner cannot confidently strip stays untouched — the caller falls back
    to strict parsing behavior on failure.
    """
    out: list[str] = []
    i = 0
    n = len(content)
    in_string = False
    while i < n:
        ch = content[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(content[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "/":
            i += 2
            while i < n and content[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            i += 2
            while i + 1 < n and not (content[i] == "*" and content[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            continue
        out.append(ch)
        i += 1
    stripped = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", stripped)


class JSONExtractor(StructuredDataExtractorMixin, MarkupConfigExtractor):
    """Extractor for JSON configuration files."""

    _structured_language = "json"
    _structured_object_type = "object"
    _structured_array_type = "array"
    _structured_array_label = "array"

    def __init__(self, parsing_config: dict[str, Any] | None = None) -> None:
        super().__init__("json", parsing_config)

    def _serialize_array(self, value: list[Any]) -> str:
        return json.dumps(value)

    def _extract_elements(
        self,
        source: bytes,
        filepath: str,
    ) -> list[Entity]:
        """Extract elements from JSON content."""
        entities: list[Entity] = []

        try:
            content = source.decode("utf-8")
            lines = content.split("\n")
            try:
                data = json.loads(content)
            except json.JSONDecodeError:
                data = json.loads(_strip_jsonc(content))
                self.logger.info(
                    "jsonc_comments_stripped",
                    filepath=filepath,
                )

            self._process_value(
                data,
                filepath,
                "root",
                entities,
                source,
            )

            if entities:
                section_count = len(
                    [e for e in entities if e.type == EntityType.SECTION]
                )
                setting_count = len(
                    [e for e in entities if e.type == EntityType.SETTING]
                )
                doc_entity = self._create_entity(
                    entity_type=EntityType.DOCUMENT,
                    name="document",
                    filepath=filepath,
                    start_line=1,
                    end_line=len(lines),
                    start_byte=0,
                    end_byte=len(source),
                    metadata={
                        "language": "json",
                        "section_count": section_count,
                        "setting_count": setting_count,
                    },
                )
                entities.insert(0, doc_entity)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.logger.warning(
                "json_parse_error",
                filepath=filepath,
                error=str(e),
            )

        return entities
