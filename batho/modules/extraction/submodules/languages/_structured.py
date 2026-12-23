"""batho/modules/extraction/submodules/languages/_structured.py — shared structured-config extraction helpers.

Tree-walk, value serialization, and CONTAINS-relationship logic shared by the
JSON, TOML, and YAML extractors. Subclasses supply the format-specific value
type labels and array serializer; entity ordering and naming stay identical to
the former per-format copies.
"""

from __future__ import annotations

import hashlib
from typing import Any

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

_STRUCTURED_TRUNCATE_LIMIT = 500


class StructuredDataExtractorMixin:
    """Shared tree walk + document containment relationships for structured formats."""

    _structured_language: str
    _structured_object_type: str
    _structured_array_type: str
    _structured_array_label: str

    def _serialize_array(self, value: list[Any]) -> str:
        raise NotImplementedError

    def _process_value(
        self,
        value: Any,
        filepath: str,
        name: str,
        entities: list[Entity],
        source: bytes,
        parent_path: str = "",
    ) -> None:
        path = f"{parent_path}.{name}" if parent_path else name

        if isinstance(value, dict):
            entities.append(
                self._create_entity(
                    entity_type=EntityType.SECTION,
                    name=path,
                    filepath=filepath,
                    start_line=1,
                    end_line=1,
                    start_byte=0,
                    end_byte=len(source),
                    metadata={
                        "language": self._structured_language,
                        "value_type": self._structured_object_type,
                        "key_count": len(value),
                    },
                )
            )
            for key, val in value.items():
                if not isinstance(key, str):
                    key = str(key)
                self._process_value(
                    val,
                    filepath,
                    key,
                    entities,
                    source,
                    parent_path=path,
                )
            return

        if isinstance(value, list):
            serialized = self._serialize_array(value)
            if len(serialized) > _STRUCTURED_TRUNCATE_LIMIT:
                truncated = serialized[:_STRUCTURED_TRUNCATE_LIMIT]
                array_hash = hashlib.md5(serialized.encode()).hexdigest()[:8]
                content = (
                    f"{truncated}... ({self._structured_array_label}"
                    f"[{len(value)}] truncated, hash: {array_hash})"
                )
            else:
                content = serialized
            entities.append(
                self._create_entity(
                    entity_type=EntityType.SECTION,
                    name=path,
                    filepath=filepath,
                    start_line=1,
                    end_line=1,
                    start_byte=0,
                    end_byte=len(source),
                    metadata={
                        "language": self._structured_language,
                        "value_type": self._structured_array_type,
                        "item_count": len(value),
                        "array_contents": content,
                    },
                )
            )
            return

        entities.append(
            self._create_entity(
                entity_type=EntityType.SETTING,
                name=path,
                filepath=filepath,
                start_line=1,
                end_line=1,
                start_byte=0,
                end_byte=len(source),
                metadata={
                    "language": self._structured_language,
                    "value": self._serialize_value(value),
                },
            )
        )

    def _serialize_value(self, value: Any) -> Any:
        if isinstance(value, (dict, list)):
            return f"<{type(value).__name__}>"
        return value

    def _extract_references(
        self,
        source: bytes,
        filepath: str,
        entities: list[Entity],
    ) -> list[Relationship]:
        relationships: list[Relationship] = []
        sections = {e.name: e for e in entities if e.type == EntityType.SECTION}
        doc = next((e for e in entities if e.type == EntityType.DOCUMENT), None)

        if doc:
            for entity in entities:
                if (
                    entity.type in (EntityType.SECTION, EntityType.SETTING)
                    and "." not in entity.name
                    and entity.id != doc.id
                ):
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=entity.id,
                            rel_type=RelationshipType.CONTAINS,
                            line=entity.start_line,
                            definition_start_byte=entity.start_byte,
                            definition_end_byte=entity.end_byte,
                        )
                    )

        for entity in entities:
            if entity.type not in (EntityType.SECTION, EntityType.SETTING):
                continue
            parts = entity.name.split(".")
            if len(parts) <= 1:
                continue
            parent_path = ".".join(parts[:-1])
            parent = sections.get(parent_path)
            if parent is None:
                for i in range(len(parts) - 2, 0, -1):
                    potential_parent = ".".join(parts[:i])
                    if potential_parent in sections:
                        parent = sections[potential_parent]
                        break
            if parent and parent.id != entity.id:
                relationships.append(
                    self._create_relationship(
                        source_id=parent.id,
                        target_id=entity.id,
                        rel_type=RelationshipType.CONTAINS,
                        line=entity.start_line,
                        definition_start_byte=entity.start_byte,
                        definition_end_byte=entity.end_byte,
                    )
                )
        return relationships
