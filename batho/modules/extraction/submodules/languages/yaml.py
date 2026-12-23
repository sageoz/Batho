"""
batho/modules/extraction/submodules/languages/yaml.py — YAML MarkupConfigExtractor subclass.

Extracts:
  - SETTING: Key-value pairs from YAML
  - SECTION: Nested mappings/sequences as sections
  - Relationships: CONTAINS (nested structures)

YAML structure:
  - Mappings: {key: value} → SECTION + SETTING
  - Sequences: [item1, item2] → SECTION
  - Documents: --- separated documents → DOCUMENT + SECTION

Structured-format entities carry placeholder whole-file byte spans
(start_byte=0, end_byte=len(source)) by design; MarkupConfigExtractor memoizes
the shared slice/hash once per parse.
"""

from __future__ import annotations

from typing import Any

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.extractor import MarkupConfigExtractor
from batho.modules.extraction.submodules.languages._structured import (
    StructuredDataExtractorMixin,
)

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


class YAMLExtractor(StructuredDataExtractorMixin, MarkupConfigExtractor):
    """Extractor for YAML configuration files."""

    _structured_language = "yaml"
    _structured_object_type = "mapping"
    _structured_array_type = "sequence"
    _structured_array_label = "sequence"

    def __init__(self, parsing_config: dict[str, Any] | None = None) -> None:
        super().__init__("yaml", parsing_config)

    def _serialize_array(self, value: list[Any]) -> str:
        return yaml.dump(value, default_flow_style=True).strip()

    def _extract_elements(
        self,
        source: bytes,
        filepath: str,
    ) -> list[Entity]:
        """Extract elements from YAML content."""
        if not YAML_AVAILABLE:
            self.logger.warning(
                "yaml_library_not_available",
                filepath=filepath,
            )
            return []

        entities: list[Entity] = []

        try:
            content = source.decode("utf-8")
            lines = content.split("\n")

            docs = list(yaml.safe_load_all(content))
            if not docs or all(doc is None for doc in docs):
                return entities

            if len(docs) == 1:
                doc_count = 1
                self._process_value(
                    docs[0],
                    filepath,
                    "root",
                    entities,
                    source,
                )
            else:
                doc_count = len(docs)
                for i, doc in enumerate(docs):
                    if doc is None:
                        continue
                    self._process_value(
                        doc,
                        filepath,
                        f"document_{i}",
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
                        "language": "yaml",
                        "document_count": doc_count,
                        "section_count": section_count,
                        "setting_count": setting_count,
                    },
                )
                entities.insert(0, doc_entity)

        except yaml.YAMLError as e:
            self.logger.debug(
                "yaml_parse_error",
                filepath=filepath,
                error=str(e),
            )
        except UnicodeDecodeError as e:
            self.logger.debug(
                "yaml_decode_error",
                filepath=filepath,
                error=str(e),
            )

        return entities
