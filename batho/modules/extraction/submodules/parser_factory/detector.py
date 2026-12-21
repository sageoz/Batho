"""
batho/modules/extraction/submodules/parser_factory/detector.py — Multi-strategy language detection.

Provides intelligent language detection beyond simple file extension matching:
1. Extension-based detection (primary)
2. Shebang line detection
3. Magic bytes detection
4. Content-based heuristics

The detector returns the language name and confidence level, enabling
graceful handling of ambiguous or unknown files.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

from .registry import (
    ext_to_lang,
    get_extractor_for_language,
    is_language_available,
    is_language_extractable,
)

_NON_SOURCE_SPECIAL_FILENAMES: frozenset[str] = frozenset({".python-version"})

# ---------------------------------------------------------------------------
# Module logger
# ---------------------------------------------------------------------------

_logger = get_logger(__name__, component="parser_factory")

_EXT_TO_LANG = ext_to_lang()

# ---------------------------------------------------------------------------
# Detection result
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """
    Result of language detection with confidence level.

    Attributes:
        language: Detected language identifier (e.g., "python", "php", "json")
        confidence: Confidence level from 0.0 to 1.0
        method: Detection method used ("plugin", "extension", "special_filename", "shebang", "magic_bytes", "heuristics")
        details: Additional details about the detection (optional)
    """

    language: str
    confidence: float
    method: str
    details: str | None = None

    def is_confident(self, threshold: float = 0.7) -> bool:
        """Check if detection confidence meets the threshold."""
        return self.confidence >= threshold

    def is_available(self) -> bool:
        """Check if the detected language has an available extractor parser."""
        return is_language_extractable(self.language) and is_language_available(
            self.language
        )


def _is_detectable_language(language: str) -> bool:
    return is_language_extractable(language)


# ---------------------------------------------------------------------------
# Detection strategies
# ---------------------------------------------------------------------------


def _detect_via_plugin(filepath: Path) -> DetectionResult | None:
    """T12: consult the language-detect hook (pack data) when a host is active.

    Returns None when no host is active or the packs cannot decide — the
    engine strategy chain then applies (byte-identical fallback). Packs
    extend, never replace, the engine registry (spec §5).
    """
    try:
        from batho_plugin.hooks import detect_language
        from batho_plugin.runtime import get_active_plugin_host

        host = get_active_plugin_host()
        if host is None:
            return None
        language = detect_language(
            str(filepath),
            host.get_map("ext_to_language") or None,
            host.get_map("special_filenames") or None,
        )
        if language:
            return DetectionResult(
                language=language,
                confidence=1.0,
                method="plugin",
                details="language pack",
            )
    except Exception as exc:  # noqa: BLE001 — detection must never crash
        _logger.debug("plugin_language_detect_failed", error=str(exc))
    return None


_OBJC_HEADER_MARKER_RE = re.compile(
    rb"@(?:interface|protocol|implementation|property|end)\b|^\s*#import\b",
    re.MULTILINE,
)


def detect_by_extension(filepath: Path, content: bytes) -> DetectionResult | None:
    """
    Detect language by file extension.

    This is the primary detection method with highest confidence.

    Args:
        filepath: Path to the file
        content: File content (unused for extension detection)

    Returns:
        DetectionResult with confidence 1.0 if extension matches, None otherwise
    """
    ext = filepath.suffix.lower()
    if ext in _EXT_TO_LANG:
        language = _EXT_TO_LANG[ext]
        if (
            ext == ".h"
            and content
            and _OBJC_HEADER_MARKER_RE.search(content[:4096])
        ):
            language = "objectivec"
        _logger.debug(
            "detection_by_extension",
            ext=ext,
            lang=language,
        )
        return DetectionResult(
            language=language,
            confidence=1.0,
            method="extension",
            details=f"Matched extension: {ext}",
        )
    return None


# Special filename mappings for extensionless files. Only languages with a
# registered extractor are mapped; unextractable container/env/make/ignore
# formats were dropped (detecting them produced per-file warnings and no
# extractable output), as was the version-string `.python-version` file.
_SPECIAL_FILENAME_MAP: dict[str, tuple[str, float]] = {
    # Build/Package files
    "PKGBUILD": ("bash", 0.8),
    # Scripts without extension
    "build": ("bash", 0.7),
    "install": ("bash", 0.7),
    "configure": ("bash", 0.7),
}


def detect_by_special_filename(
    filepath: Path, content: bytes
) -> DetectionResult | None:
    """
    Detect language/format by special filename patterns.

    Only special names that resolve to an extractable language are mapped
    (e.g. PKGBUILD/build/install/configure → bash); unextractable container,
    environment, make, ignore, and version files fall through to None.

    Args:
        filepath: Path to the file
        content: File content (unused for special filename detection)

    Returns:
        DetectionResult with confidence 1.0 if special filename matches, None otherwise
    """
    # Get the filename (without directory path)
    filename = filepath.name
    if filename in _NON_SOURCE_SPECIAL_FILENAMES:
        return None

    # Check exact match
    if filename in _SPECIAL_FILENAME_MAP:
        language, confidence = _SPECIAL_FILENAME_MAP[filename]
        if not _is_detectable_language(language):
            _logger.debug(
                "detection_skipped_unextractable",
                filename=filename,
                lang=language,
            )
            return None
        _logger.debug(
            "detection_by_special_filename",
            filename=filename,
            lang=language,
        )
        return DetectionResult(
            language=language,
            confidence=confidence,
            method="special_filename",
            details=f"Matched special filename: {filename}",
        )

    return None


# Shebang patterns for common interpreted languages
_SHEBANG_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Python
    (re.compile(rb"^#!.*\bpython[0-9.]*\b"), "python"),
    # Ruby
    (re.compile(rb"^#!.*\bruby\b"), "ruby"),
    # Perl
    (re.compile(rb"^#!.*\bperl[0-9.]*\b"), "perl"),
    # Bash/Shell
    (re.compile(rb"^#!.*\b/bash\b"), "bash"),
    (re.compile(rb"^#!.*\b/sh\b"), "bash"),
    (re.compile(rb"^#!.*\bzsh\b"), "bash"),
    (re.compile(rb"^#!.*\bfish\b"), "bash"),
    (re.compile(rb"^#!.*\bksh\b"), "bash"),
    # Node.js
    (re.compile(rb"^#!.*\bnode\b"), "javascript"),
    # PHP
    (re.compile(rb"^#!.*\bphp\b"), "php"),
    # Lua
    (re.compile(rb"^#!.*\blua\b"), "lua"),
    # R
    (re.compile(rb"^#!.*\bR\b"), "r"),
    (re.compile(rb"^#!.*\bRscript\b"), "r"),
]


def detect_by_shebang(content: bytes) -> DetectionResult | None:
    """
    Detect language by shebang line (#!).

    The shebang is typically the first line of executable script files.

    Args:
        content: File content (at least first line needed)

    Returns:
        DetectionResult with confidence 0.9 if shebang matches, None otherwise
    """
    if not content:
        return None

    # Find the first line
    first_line_end = content.find(b"\n")
    if first_line_end == -1:
        first_line = content
    else:
        first_line = content[:first_line_end]

    # Check if it starts with shebang
    if not first_line.startswith(b"#!"):
        return None

    # Try each shebang pattern
    for pattern, language in _SHEBANG_PATTERNS:
        if pattern.search(first_line):
            _logger.debug(
                "detection_by_shebang",
                lang=language,
                shebang=first_line[:50].decode("utf-8", errors="replace"),
            )
            return DetectionResult(
                language=language,
                confidence=0.9,
                method="shebang",
                details=first_line[:50].decode("utf-8", errors="replace").strip(),
            )

    return None


# Magic bytes patterns for binary/compiled formats. Binary containers (ELF,
# class, PDF, ZIP, GZIP) have no extractor and must not be misclassified as
# source/config languages; read_file_bytes' binary guard drops them upstream.
_MAGIC_BYTES_PATTERNS: list[tuple[bytes, str, float]] = []


def detect_by_magic_bytes(content: bytes) -> DetectionResult | None:
    """
    Detect language by magic bytes (file signature).

    Magic bytes are characteristic byte sequences at the start of files.

    Args:
        content: File content (first few bytes needed)

    Returns:
        DetectionResult with confidence based on magic byte specificity, or None
    """
    if len(content) < 4:
        return None

    # Check first 16 bytes for magic patterns
    prefix = content[:16]

    for magic, language, confidence in _MAGIC_BYTES_PATTERNS:
        if prefix.startswith(magic):
            _logger.debug(
                "detection_by_magic_bytes",
                lang=language,
                magic=magic.hex(),
            )
            return DetectionResult(
                language=language,
                confidence=confidence,
                method="magic_bytes",
                details=f"Magic bytes: {magic.hex()}",
            )

    return None


# Content-based heuristics for common patterns
_CONTENT_HEURISTICS: list[tuple[re.Pattern[str], str, float]] = [
    # PHP (<?php or <?= tag)
    (re.compile(rb"<\?php\s", re.IGNORECASE), "php", 0.9),
    (re.compile(rb"<\?="), "php", 0.7),  # Short echo tag
    # Hack (<?hh tag)
    (re.compile(rb"<\?hh\b", re.IGNORECASE), "hack", 0.9),
    # HTML/XML
    (
        re.compile(
            rb"^\s*<(!DOCTYPE|html|head|body|div|span|p|a|script|style)", re.IGNORECASE
        ),
        "html",
        0.8,
    ),
    (re.compile(rb"^\s*<\?xml\s+version="), "html", 0.9),
    # TOML (table headers) - Check BEFORE JSON since [section] is valid TOML
    (re.compile(rb"^\[[\w.-]+\]"), "toml", 0.8),
    # JSON (starts with { or [ and is valid JSON)
    (re.compile(rb"^\s*\{"), "json", 0.7),
    (re.compile(rb"^\s*\["), "json", 0.7),
    # YAML (document start or common YAML patterns)
    (re.compile(rb"^---\s*$", re.MULTILINE), "yaml", 0.8),
    (re.compile(rb"^\w+:\s*$", re.MULTILINE), "yaml", 0.5),  # Key-value without quotes
    # CSS
    (re.compile(rb"^\s*[@.]?[a-z-]+\s*\{", re.IGNORECASE), "css", 0.7),
    # Markdown (common patterns)
    (re.compile(rb"^#{1,6}\s+", re.MULTILINE), "markdown", 0.6),
    (re.compile(rb"^\*\*[^*]+\*\*", re.MULTILINE), "markdown", 0.5),
    # HCL/Terraform
    (re.compile(rb"^\s*resource\s+", re.MULTILINE), "hcl", 0.8),
    (re.compile(rb"^\s*variable\s+", re.MULTILINE), "hcl", 0.8),
    (re.compile(rb"^\s*provider\s+", re.MULTILINE), "hcl", 0.8),
]


def detect_by_content_heuristics(content: bytes) -> DetectionResult | None:
    """
    Detect language by content patterns and heuristics.

    This is a fallback method when extension, shebang, and magic bytes
    don't provide a definitive answer.

    Args:
        content: File content for pattern matching

    Returns:
        DetectionResult with confidence based on pattern specificity, or None
    """
    if not content:
        return None

    # Limit content for performance
    sample = content[:4096]

    for pattern, language, confidence in _CONTENT_HEURISTICS:
        if pattern.search(sample):
            _logger.debug(
                "detection_by_heuristics",
                lang=language,
                confidence=confidence,
            )
            return DetectionResult(
                language=language,
                confidence=confidence,
                method="heuristics",
                details=f"Matched pattern: {pattern.pattern}",
            )

    return None


# ---------------------------------------------------------------------------
# Language detector
# ---------------------------------------------------------------------------


class LanguageDetector:
    """
    Multi-strategy language detector.

    Detection is performed in order of confidence:
    1. Extension (highest confidence)
    2. Shebang
    3. Magic bytes
    4. Content heuristics (lowest confidence)

    The detector automatically handles graceful degradation by checking
    if the detected language has an available parser.
    """

    # Detection strategies in order of priority
    STRATEGIES: list[tuple[str, Callable[..., DetectionResult | None]]] = [
        ("extension", detect_by_extension),
        ("special_filename", detect_by_special_filename),
        ("shebang", detect_by_shebang),
        ("magic_bytes", detect_by_magic_bytes),
        ("heuristics", detect_by_content_heuristics),
    ]

    def __init__(self, min_confidence: float = 0.5) -> None:
        """
        Initialize the language detector.

        Args:
            min_confidence: Minimum confidence threshold for detection.
                           Lower confidence results are treated as unknown.
        """
        self._min_confidence = min_confidence

    def detect(
        self,
        filepath: Path,
        content: bytes,
    ) -> DetectionResult | None:
        """
        Detect language using multiple strategies.

        Args:
            filepath: Path to the file (used for extension detection)
            content: File content (used for shebang, magic bytes, heuristics)

        Returns:
            DetectionResult with confidence >= min_confidence, or None if
            no language could be detected with sufficient confidence.
        """
        # Content-aware ".h" disambiguation runs before pack/extension
        # strategies so Objective-C headers are not misread as C.
        if (
            filepath.suffix.lower() == ".h"
            and content
            and _OBJC_HEADER_MARKER_RE.search(content[:4096])
        ):
            return DetectionResult(
                language="objectivec",
                confidence=1.0,
                method="extension",
                details="Matched extension: .h",
            )

        # T12: plugin language pack decides first when a host is active
        # (ON_FILE_DETECTED hook, pack data); None → engine strategy chain
        # (packs extend, never replace, the engine registry — spec §5).
        plugin_result = _detect_via_plugin(filepath)
        if (
            plugin_result is not None
            and plugin_result.confidence >= self._min_confidence
            and _is_detectable_language(plugin_result.language)
            and filepath.name not in _NON_SOURCE_SPECIAL_FILENAMES
        ):
            return plugin_result

        # Try each strategy in order of priority
        for strategy_name, strategy_fn in self.STRATEGIES:
            # Extension and special_filename detection need filepath, others use content
            if strategy_name in ("extension", "special_filename"):
                result = strategy_fn(filepath, content)
            else:
                result = strategy_fn(content)

            if (
                result
                and result.confidence >= self._min_confidence
                and _is_detectable_language(result.language)
                and not (
                    result.method == "special_filename"
                    and filepath.name in _NON_SOURCE_SPECIAL_FILENAMES
                )
            ):
                return result

        _logger.debug(
            "detection_failed",
            filepath=str(filepath),
            min_confidence=self._min_confidence,
        )
        return None

    def detect_with_fallback(
        self,
        filepath: Path,
        content: bytes,
    ) -> DetectionResult | None:
        """
        Detect language with fallback to extension-only detection.

        If full detection fails, this method tries extension detection
        even with lower confidence, as extension is often reliable even
        if the content doesn't match expected patterns.

        Args:
            filepath: Path to the file
            content: File content

        Returns:
            DetectionResult if any detection succeeded, None otherwise
        """
        # First try full detection
        result = self.detect(filepath, content)
        if result is not None:
            return result

        # Fallback: try special filename detection (confidence gate and
        # extractability still apply — fallback never bypasses min_confidence)
        result = detect_by_special_filename(filepath, content)
        if (
            result is not None
            and result.confidence >= self._min_confidence
            and _is_detectable_language(result.language)
        ):
            _logger.debug(
                "detection_fallback_to_special_filename",
                filepath=str(filepath),
                lang=result.language,
            )
            return result

        # Fallback: try extension only with lower threshold
        result = detect_by_extension(filepath, content)
        if (
            result is not None
            and _is_detectable_language(result.language)
        ):
            _logger.debug(
                "detection_fallback_to_extension",
                filepath=str(filepath),
                lang=result.language,
            )
            return result

        return None

    def get_extractor(
        self,
        filepath: Path,
        content: bytes,
    ) -> object | None:
        """
        Detect language and return an extractor instance.

        This is a convenience method that combines detection with
        extractor retrieval. It only returns an extractor if:
        1. Language was detected with sufficient confidence
        2. The language parser is available

        Args:
            filepath: Path to the file
            content: File content

        Returns:
            An ASTExtractor instance, or None if detection failed
            or the language parser is not available.
        """
        result = self.detect_with_fallback(filepath, content)
        if result is None:
            return None

        # Check if parser is available
        if not result.is_available():
            _logger.debug(
                "detector_parser_not_available",
                lang=result.language,
                method=result.method,
            )
            return None

        return get_extractor_for_language(result.language)


# ---------------------------------------------------------------------------
# Convenience instances
# ---------------------------------------------------------------------------

# Default detector with standard confidence threshold
default_detector = LanguageDetector(min_confidence=0.5)

# Permissive detector with lower threshold for more detections
permissive_detector = LanguageDetector(min_confidence=0.3)

# Strict detector for higher confidence requirements
strict_detector = LanguageDetector(min_confidence=0.7)


# ---------------------------------------------------------------------------
# Convenience functions
# ---------------------------------------------------------------------------

__all__ = [
    "DetectionResult",
    "LanguageDetector",
    "default_detector",
    "permissive_detector",
    "strict_detector",
    "detect_by_extension",
    "detect_by_special_filename",
    "detect_by_shebang",
    "detect_by_magic_bytes",
    "detect_by_content_heuristics",
    "detect_language",
    "detect_language_with_fallback",
]


def detect_language(
    filepath: str | Path,
    content: bytes,
) -> DetectionResult | None:
    """
    Detect language for a file using the default detector.

    Args:
        filepath: Path to the file
        content: File content

    Returns:
        DetectionResult if language detected, None otherwise
    """
    return default_detector.detect(Path(filepath), content)


def detect_language_with_fallback(
    filepath: str | Path,
    content: bytes,
) -> DetectionResult | None:
    """
    Detect language with fallback strategy.

    Args:
        filepath: Path to the file
        content: File content

    Returns:
        DetectionResult if language detected, None otherwise
    """
    return default_detector.detect_with_fallback(Path(filepath), content)
