"""
context/languages/hcl.py — HCL (Terraform) MarkupConfigExtractor subclass.

Extracts:
  - SETTING: Key-value pairs in HCL
  - SECTION: Blocks (resource, variable, output, etc.)
  - Relationships: CONTAINS (blocks contain settings)

HCL/Terraform structure:
  - Blocks: resource "type" "name" { } → SECTION
  - Attributes: key = value → SETTING
  - Nested blocks: → SECTION
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from batho.core.schemas import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
    SymbolRole,
)
from batho.modules.extraction.extractor import (
    MarkupConfigExtractor,
    build_char_to_byte_offsets,
    make_line_resolver,
)

# Precompiled regex patterns for performance
_BLOCK_PATTERN = re.compile(
    r'([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:"([^"]*)"\s*)?(?:"([^"]*)"\s*)?\{',
)
_ATTR_PATTERN = re.compile(
    r"^[ \t]*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+)$",
    re.MULTILINE,
)
_REF_PATTERN = re.compile(r'resource\s+"([^"]+)"\s+"([^"]+)"')
_VAR_REF_PATTERN = re.compile(r"var\.([a-zA-Z_][a-zA-Z0-9_]*)")
_MODULE_REF_PATTERN = re.compile(r"module\.\w+")


class HCLExtractor(MarkupConfigExtractor):
    """Extractor for HCL and Terraform files."""

    def __init__(self, parsing_config: dict[str, Any] | None = None) -> None:
        super().__init__("hcl", parsing_config)

    def _extract_elements(
        self,
        source: bytes,
        filepath: str,
    ) -> list[Entity]:
        """Extract elements from HCL content."""
        entities: list[Entity] = []

        try:
            content = source.decode("utf-8")
            byte_offsets = build_char_to_byte_offsets(content)
            get_line_from_offset = make_line_resolver(content)

            lines = content.split("\n")
            block_count = 0

            # Track brace positions for proper parsing
            brace_positions = []
            in_string = False
            escape_next = False

            for i, char in enumerate(content):
                if escape_next:
                    escape_next = False
                    continue
                if char == "\\":
                    escape_next = True
                    continue
                if char == '"':
                    in_string = not in_string
                if not in_string:
                    if char == "{":
                        brace_positions.append(("open", i))
                    elif char == "}":
                        brace_positions.append(("close", i))

            # Parse HCL blocks
            # Pattern: block_type "label1" "label2" { ... }
            block_ranges: list[tuple[int, int]] = []
            for match in _BLOCK_PATTERN.finditer(content):
                block_type = match.group(1)
                label1 = match.group(2) or ""
                label2 = match.group(3) or ""

                start_char = match.start()
                block_body_start = match.end()
                close_char = self._find_block_end(
                    content, block_body_start - 1, brace_positions
                )
                end_char = min(close_char + 1, len(content))
                block_content = content[block_body_start:close_char]
                block_ranges.append((start_char, end_char))

                start_byte = byte_offsets[start_char]
                end_byte = byte_offsets[end_char]
                start_line = get_line_from_offset(start_char)
                end_line = get_line_from_offset(end_char)

                # Build block name
                if label1 and label2:
                    block_name = f"{block_type}.{label1}.{label2}"
                elif label1:
                    block_name = f"{block_type}.{label1}"
                else:
                    block_name = block_type

                # Create block entity
                block_entity = self._create_entity(
                    entity_type=EntityType.SECTION,
                    name=block_name,
                    filepath=filepath,
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    metadata={
                        "language": "hcl",
                        "block_type": block_type,
                        "label1": label1,
                        "label2": label2,
                    },
                )
                entities.append(block_entity)
                block_count += 1

                # Extract attributes within the block
                self._extract_attributes(
                    block_content,
                    filepath,
                    block_name,
                    entities,
                    get_line_from_offset=get_line_from_offset,
                    byte_offsets=byte_offsets,
                    char_offset=block_body_start,
                )

            # Also extract top-level attributes (not inside blocks)
            self._extract_attributes(
                content,
                filepath,
                "root",
                entities,
                get_line_from_offset=get_line_from_offset,
                byte_offsets=byte_offsets,
                exclude_blocks=True,
                exclude_ranges=tuple(block_ranges),
            )

            # Document entity
            if entities:
                doc_entity = self._create_entity(
                    entity_type=EntityType.DOCUMENT,
                    name="document",
                    filepath=filepath,
                    start_line=1,
                    end_line=len(lines),
                    start_byte=0,
                    end_byte=len(source),
                    metadata={
                        "language": "hcl",
                        "block_count": block_count,
                    },
                )
                entities.insert(0, doc_entity)

        except UnicodeDecodeError as e:
            self.logger.debug(
                "hcl_decode_error",
                filepath=filepath,
                error=str(e),
            )

        return entities

    def _find_block_end(
        self, content: str, start_pos: int, brace_positions: list
    ) -> int:
        """Find the matching closing brace for a block."""
        depth = 1
        for pos_type, pos in brace_positions:
            if pos <= start_pos:
                continue
            if pos_type == "open":
                depth += 1
            elif pos_type == "close":
                depth -= 1
                if depth == 0:
                    return pos
        return len(content)

    def _extract_attributes(
        self,
        content: str,
        filepath: str,
        parent_path: str,
        entities: list[Entity],
        *,
        get_line_from_offset: Callable[[int], int],
        byte_offsets: list[int],
        char_offset: int = 0,
        exclude_blocks: bool = False,
        exclude_ranges: tuple[tuple[int, int], ...] = (),
    ) -> None:
        """Extract key-value attributes from HCL content."""
        for match in _ATTR_PATTERN.finditer(content):
            key = match.group(1)
            value = match.group(2).strip()
            start_char = char_offset + match.start(1)
            end_char = char_offset + match.end()

            if exclude_blocks and any(
                low <= start_char < high for low, high in exclude_ranges
            ):
                continue

            start_byte = byte_offsets[start_char]
            end_byte = byte_offsets[end_char]
            start_line = get_line_from_offset(start_char)

            attr_path = f"{parent_path}.{key}" if parent_path != "root" else key

            # Create attribute entity
            attr_entity = self._create_entity(
                entity_type=EntityType.SETTING,
                name=attr_path,
                filepath=filepath,
                start_line=start_line,
                end_line=start_line,
                start_byte=start_byte,
                end_byte=end_byte,
                metadata={
                    "language": "hcl",
                    "key": key,
                    "value": value[:100],  # Truncate for metadata
                },
            )
            entities.append(attr_entity)

    def _extract_references(
        self,
        source: bytes,
        filepath: str,
        entities: list[Entity],
    ) -> list[Relationship]:
        """Extract relationships from HCL content."""
        relationships: list[Relationship] = []

        try:
            content = source.decode("utf-8")
            byte_offsets = build_char_to_byte_offsets(content)
            get_line_from_offset = make_line_resolver(content)

            # Build entity lookup
            sections = {e.name: e for e in entities if e.type == EntityType.SECTION}
            settings = {e.name: e for e in entities if e.type == EntityType.SETTING}
            documents = {e.name: e for e in entities if e.type == EntityType.DOCUMENT}
            doc = documents.get("document")

            # Create CONTAINS relationships
            # Document → Blocks
            if doc:
                for section in sections.values():
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=section.id,
                            rel_type=RelationshipType.CONTAINS,
                            line=section.start_line,
                            definition_start_byte=section.start_byte,
                            definition_end_byte=section.end_byte,
                        )
                    )

            # Blocks → Settings
            for setting in settings.values():
                # Parse parent from setting name
                parts = setting.name.rsplit(".", 1)
                if len(parts) == 2:
                    parent_name = parts[0]
                    # Check if parent is a section
                    parent = sections.get(parent_name)
                    if parent:
                        relationships.append(
                            self._create_relationship(
                                source_id=parent.id,
                                target_id=setting.id,
                                rel_type=RelationshipType.CONTAINS,
                                line=setting.start_line,
                                definition_start_byte=setting.start_byte,
                                definition_end_byte=setting.end_byte,
                            )
                        )
                    elif doc and parent_name != "root":
                        # Top-level setting in document
                        relationships.append(
                            self._create_relationship(
                                source_id=doc.id,
                                target_id=setting.id,
                                rel_type=RelationshipType.CONTAINS,
                                line=setting.start_line,
                                definition_start_byte=setting.start_byte,
                                definition_end_byte=setting.end_byte,
                            )
                        )

            # Extract references to other resources
            # resource "type" "name"
            for match in _REF_PATTERN.finditer(content):
                ref_type = match.group(1)
                ref_name = match.group(2)
                line_no = get_line_from_offset(match.start())
                ref_start = byte_offsets[match.start()]
                ref_end = byte_offsets[match.end()]

                if doc:
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=f"resource:{ref_type}.{ref_name}",
                            rel_type=RelationshipType.READS,
                            line=line_no,
                            reference_start_byte=ref_start,
                            reference_end_byte=ref_end,
                            roles=SymbolRole.ReadAccess,
                        )
                    )

            # Extract variable references: var.name
            for match in _VAR_REF_PATTERN.finditer(content):
                var_name = match.group(1)
                line_no = get_line_from_offset(match.start())
                ref_start = byte_offsets[match.start()]
                ref_end = byte_offsets[match.end()]

                if doc:
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=f"variable:{var_name}",
                            rel_type=RelationshipType.USES,
                            line=line_no,
                            reference_start_byte=ref_start,
                            reference_end_byte=ref_end,
                            roles=SymbolRole.ReadAccess,
                        )
                    )

            # Extract module references
            for match in _MODULE_REF_PATTERN.finditer(content):
                module_ref = match.group(0)
                line_no = get_line_from_offset(match.start())
                ref_start = byte_offsets[match.start()]
                ref_end = byte_offsets[match.end()]

                if doc:
                    relationships.append(
                        self._create_relationship(
                            source_id=doc.id,
                            target_id=module_ref,
                            rel_type=RelationshipType.READS,
                            line=line_no,
                            reference_start_byte=ref_start,
                            reference_end_byte=ref_end,
                            roles=SymbolRole.ReadAccess,
                        )
                    )

        except UnicodeDecodeError as e:
            self.logger.debug(
                "hcl_references_decode_error",
                filepath=filepath,
                error=str(e),
            )

        return relationships
