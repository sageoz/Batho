"""batho/modules/extraction/submodules/parser_factory/__init__.py — Parser factory package facade."""

from __future__ import annotations

from ._queries import list_supported_languages
from .detector import (
    DetectionResult,
    LanguageDetector,
    default_detector,
    detect_language,
    detect_language_with_fallback,
    permissive_detector,
    strict_detector,
)
from .factory import ConfigurableExtractor, create_extractor
from .registry import (
    REGISTRY,
    ext_to_lang,
    get_extensions_for_language,
    get_extractor,
    get_extractor_for_language,
    get_language_for_extension,
    is_language_available,
)

__all__ = [
    "REGISTRY",
    "ext_to_lang",
    "get_extractor",
    "get_extractor_for_language",
    "get_extensions_for_language",
    "get_language_for_extension",
    "is_language_available",
    "list_supported_languages",
    "DetectionResult",
    "LanguageDetector",
    "default_detector",
    "permissive_detector",
    "strict_detector",
    "detect_language",
    "detect_language_with_fallback",
    "ConfigurableExtractor",
    "create_extractor",
]
