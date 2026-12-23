"""batho/modules/extraction/fallback_parser.py — Text heuristics for syntax-broken files."""

from __future__ import annotations

import bisect
import re
from pathlib import Path

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.extraction_result import (
    ExtractionError,
    ExtractionResult,
    ExtractionStatus,
)
from batho.utils.logging import get_logger

logger = get_logger(__name__, component="fallback_parser")

_PY_FUNC_PATTERN = re.compile(r"^[ \t]*def\s+([^\W0-9]\w*)\s*\(", re.MULTILINE)
_PY_CLASS_PATTERN = re.compile(r"^[ \t]*class\s+([^\W0-9]\w*)", re.MULTILINE)
_JS_FUNC_PATTERN = re.compile(
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([^\W0-9]\w*)\s*\("
)
_JS_CLASS_PATTERN = re.compile(
    r"(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([^\W0-9]\w*)"
)


class FallbackParser:
    """Text-based fallback parser for files whose AST parse failed."""

    def parse_file(self, file_path: Path, content: bytes) -> ExtractionResult:
        """Attempt fallback parsing for a failed file."""
        try:
            content_str = content.decode("utf-8", errors="replace")
            entities = self._extract_entities_text(content_str, file_path)
            return ExtractionResult(
                status=ExtractionStatus.PARTIAL,
                entities=entities,
                relationships=[],
                errors=[],
                file_path=str(file_path),
                fallback_used=True,
            )
        except Exception as exc:
            logger.warning(
                "fallback_parse_failed",
                filepath=str(file_path),
                error=str(exc),
            )
            return ExtractionResult(
                status=ExtractionStatus.FAILED,
                entities=[],
                relationships=[],
                errors=[
                    ExtractionError(
                        error_type="fallback_failed",
                        message=str(exc),
                    )
                ],
                file_path=str(file_path),
                fallback_used=True,
            )

    def _extract_entities_text(self, content: str, file_path: Path) -> list[Entity]:
        """Extract entities using cross-language text-based heuristics."""
        entities: list[Entity] = []

        line_starts = [0]
        for i, char in enumerate(content):
            if char == "\n":
                line_starts.append(i + 1)

        def byte_offset_to_line(byte_offset: int) -> int:
            return bisect.bisect_right(line_starts, byte_offset)

        try:
            content.encode("ascii")

            def char_offset_to_byte(char_offset: int) -> int:
                return min(char_offset, len(content))

        except UnicodeEncodeError:
            cumulative_bytes = [0] * (len(content) + 1)
            byte_pos = 0
            for i, char in enumerate(content):
                cumulative_bytes[i] = byte_pos
                byte_pos += len(char.encode("utf-8", "replace"))
            cumulative_bytes[len(content)] = byte_pos

            def char_offset_to_byte(char_offset: int) -> int:
                return cumulative_bytes[min(char_offset, len(content))]

        for match in _PY_FUNC_PATTERN.finditer(content):
            end_idx = content.find("\n", match.end())
            if end_idx == -1:
                end_idx = match.end()
            start_line = byte_offset_to_line(match.start())
            end_line = byte_offset_to_line(end_idx)
            entities.append(
                Entity(
                    type=EntityType.FUNCTION,
                    name=match.group(1),
                    file=str(file_path),
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=char_offset_to_byte(match.start()),
                    end_byte=char_offset_to_byte(end_idx),
                    raw_content=content[match.start() : end_idx],
                )
            )

        for match in _PY_CLASS_PATTERN.finditer(content):
            end_idx = content.find("\n", match.end())
            if end_idx == -1:
                end_idx = match.end()
            start_line = byte_offset_to_line(match.start())
            end_line = byte_offset_to_line(end_idx)
            entities.append(
                Entity(
                    type=EntityType.CLASS,
                    name=match.group(1),
                    file=str(file_path),
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=char_offset_to_byte(match.start()),
                    end_byte=char_offset_to_byte(end_idx),
                    raw_content=content[match.start() : end_idx],
                )
            )

        for match in _JS_FUNC_PATTERN.finditer(content):
            end_idx = content.find("\n", match.end())
            if end_idx == -1:
                end_idx = match.end()
            start_line = byte_offset_to_line(match.start())
            end_line = byte_offset_to_line(end_idx)
            entities.append(
                Entity(
                    type=EntityType.FUNCTION,
                    name=match.group(1),
                    file=str(file_path),
                    start_line=start_line,
                    end_line=end_line,
                    start_byte=char_offset_to_byte(match.start()),
                    end_byte=char_offset_to_byte(end_idx),
                    raw_content=content[match.start() : end_idx],
                )
            )

        for match in _JS_CLASS_PATTERN.finditer(content):
            end_idx = content.find("\n", match.end())
            if end_idx == -1:
                end_idx = match.end()
            start_line = byte_offset_to_line(match.start())
            entities.append(
                Entity(
                    type=EntityType.CLASS,
                    name=match.group(1),
                    file=str(file_path),
                    start_line=start_line,
                    end_line=start_line,
                    start_byte=char_offset_to_byte(match.start()),
                    end_byte=char_offset_to_byte(end_idx),
                    raw_content=content[match.start() : end_idx],
                )
            )

        unique_entities: dict[tuple[str, EntityType, int], Entity] = {}
        for ent in entities:
            key = (ent.name, ent.type, ent.start_line)
            if key not in unique_entities:
                unique_entities[key] = ent

        return list(unique_entities.values())
