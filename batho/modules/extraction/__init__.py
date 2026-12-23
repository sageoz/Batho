"""batho/modules/extraction/__init__.py — Public extraction facade."""

from __future__ import annotations

from .ast_cache import AstCache as AstCache
from .extraction_result import ExtractionError as ExtractionError
from .extraction_result import ExtractionResult as ExtractionResult
from .extraction_result import ExtractionStatus as ExtractionStatus
from .extractor import ASTExtractor as ASTExtractor
from .extractor import MarkupConfigExtractor as MarkupConfigExtractor
from .fallback_parser import FallbackParser as FallbackParser
from .pipeline import extract_and_emit_parallel as extract_and_emit_parallel
from .scope_manager import ScopeManager as ScopeManager
from .scope_manager import SymbolInfo as SymbolInfo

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
