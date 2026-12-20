"""batho/modules/extraction/__init__.py — Public extraction facade."""

from __future__ import annotations

from .ast_cache import AstCache as AstCache
from .extraction_result import (
    ExtractionError as ExtractionError,
    ExtractionResult as ExtractionResult,
    ExtractionStatus as ExtractionStatus,
)
from .extractor import ASTExtractor as ASTExtractor, MarkupConfigExtractor as MarkupConfigExtractor
from .fallback_parser import FallbackParser as FallbackParser
from .pipeline import extract_and_emit_parallel as extract_and_emit_parallel
from .scope_manager import ScopeManager as ScopeManager, SymbolInfo as SymbolInfo

__all__ = [
    "ASTExtractor",
    "AstCache",
    "ExtractionError",
    "ExtractionResult",
    "ExtractionStatus",
    "FallbackParser",
    "MarkupConfigExtractor",
    "ScopeManager",
    "SymbolInfo",
    "extract_and_emit_parallel",
]
