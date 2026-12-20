"""batho/modules/extraction/extraction_result.py — Extraction outcome value objects."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from batho.core.schemas import Entity, Relationship


class ExtractionStatus(Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExtractionError:
    """Error encountered during extraction."""

    error_type: str
    message: str
    line: int | None = None
    column: int | None = None


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Extraction outcome with status tracking."""

    status: ExtractionStatus
    entities: list[Entity]
    relationships: list[Relationship]
    errors: list[ExtractionError]
    file_path: str
    fallback_used: bool = False

    @property
    def success_rate(self) -> float:
        """Ratio of extracted entities to total entities plus errors."""
        total = len(self.entities) + len(self.errors)
        if total == 0:
            return 1.0
        return len(self.entities) / total
