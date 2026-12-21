"""
batho/modules/extraction/submodules/languages/toml.py — TOML MarkupConfigExtractor subclass.

Extracts:
  - SETTING: Key-value pairs from TOML
  - SECTION: Tables/arrays as sections
  - Relationships: CONTAINS (nested structures)

TOML structure:
  - Key-value pairs: key = value → SETTING
  - Tables: [section] → SECTION
  - Array of tables: [[section.sub]] → SECTION

Structured-format entities carry placeholder whole-file byte spans
(start_byte=0, end_byte=len(source)) by design; MarkupConfigExtractor memoizes
the shared slice/hash once per parse.
"""

from __future__ import annotations

import json
import tomllib
from typing import Any

from batho.modules.extraction.extractor import MarkupConfigExtractor
from batho.modules.extraction.submodules.languages._structured import (
    StructuredDataExtractorMixin,
)
from batho.core.schemas import Entity, EntityType


class TOMLExtractor(StructuredDataExtractorMixin, MarkupConfigExtractor):
    """Extractor for TOML configuration files."""

    _structured_language = "toml"
    _structured_object_type = "table"
    _structured_array_type = "array"
    _structured_array_label = "array"

    def __init__(self, parsing_config: dict[str, Any] | None = None) -> None:
        super().__init__("toml", parsing_config)

    def _serialize_array(self, value: list[Any]) -> str:
        return json.dumps(value, default=str)

    def _extract_elements(
        self,
        source: bytes,
        filepath: str,
    ) -> list[Entity]:
        """Extract elements from TOML content."""
        entities: list[Entity] = []

        try:
            content = source.decode("utf-8")
            lines = content.split("\n")
            data = tomllib.loads(content)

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
                        "language": "toml",
                        "section_count": section_count,
                        "setting_count": setting_count,
                    },
                )
                entities.insert(0, doc_entity)
        except Exception as e:
            self.logger.debug(
                "toml_parse_error",
                filepath=filepath,
                error=str(e),
            )

        return entities
