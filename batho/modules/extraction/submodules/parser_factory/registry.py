"""batho/modules/extraction/submodules/parser_factory/registry.py — Extension to ASTExtractor registry.

``REGISTRY`` / :func:`ext_to_lang` expose an immutable mapping from lowercase
file extension (including the leading dot) to the language identifier.  The
language → extractor factory map and per-language extractor instances are
built lazily and cached so each parser is initialised at most once per
process.

``".h"`` defaults deterministically to C; content-aware Objective-C header
detection lives in :mod:`batho.modules.extraction.submodules.parser_factory.detector`
so callers that only have an extension still get a stable contract.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from tree_sitter_language_pack import get_language

from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from batho.modules.extraction.extractor import ASTExtractor

# ---------------------------------------------------------------------------
# Module logger
# ----------------------------------------------------------------------------

_logger = get_logger(__name__, component="parser_factory")

# ---------------------------------------------------------------------------
# Extension → language name mapping (supports multiple extensions per language)
# ---------------------------------------------------------------------------

# Import lazily inside _CLASS_MAP to avoid circular imports at parse time.
# The registry itself is lightweight until get_extractor() is first called.
_EXT_TO_LANG: dict[str, str] = {
    # Python
    ".py": "python",
    ".pyi": "python",
    # TypeScript
    ".ts": "typescript",
    ".tsx": "typescript",
    # JavaScript
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    # Rust
    ".rs": "rust",
    # Go
    ".go": "go",
    # Java
    ".java": "java",
    # Ruby
    ".rb": "ruby",
    # C
    ".c": "c",
    ".h": "c",
    # C++
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    # -----------------------------------------------------------------------
    # NEW: Additional Programming Languages
    # -----------------------------------------------------------------------
    # PHP
    ".php": "php",
    # C#
    ".cs": "csharp",
    # Kotlin
    ".kt": "kotlin",
    ".kts": "kotlin",
    # Swift
    ".swift": "swift",
    # Scala
    ".scala": "scala",
    ".sc": "scala",
    # Dart
    ".dart": "dart",
    # Haskell
    ".hs": "haskell",
    ".lhs": "haskell",
    # Julia
    ".jl": "julia",
    # Erlang
    ".erl": "erlang",
    ".hrl": "erlang",
    # OCaml
    ".ml": "ocaml",
    ".mli": "ocaml",
    # Lua
    ".lua": "lua",
    # R
    ".r": "r",
    # Perl
    ".pl": "perl",
    ".pm": "perl",
    # Verilog
    ".v": "verilog",
    ".sv": "verilog",
    ".vh": "verilog",
    # Zig
    ".zig": "zig",
    # Bash/Shell
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".fish": "bash",
    ".ksh": "bash",
    ".dash": "bash",
    # Objective-C (".h" defaults to C in this extension map; the detector
    # disambiguates Objective-C headers by content)
    ".m": "objectivec",
    ".mm": "objectivec",
    # Agda
    ".agda": "agda",
    # Hack
    ".hack": "hack",
    # -----------------------------------------------------------------------
    # NEW: Markup/Config Languages
    # -----------------------------------------------------------------------
    # JSON
    ".json": "json",
    # YAML
    ".yaml": "yaml",
    ".yml": "yaml",
    # TOML
    ".toml": "toml",
    # HTML
    ".html": "html",
    ".htm": "html",
    # CSS
    ".css": "css",
    ".scss": "css",
    ".sass": "css",
    ".less": "css",
    # Markdown
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdown": "markdown",
    ".mkd": "markdown",
    ".mkdn": "markdown",
    # HCL/Terraform
    ".hcl": "hcl",
    ".tf": "hcl",
    ".tfvars": "hcl",
}

# Languages that use tree-sitter but may not be available
# Format: language_name -> tree-sitter-language-pack identifier
# This is derived from _EXT_TO_LANG values - languages we support
_TREE_SITTER_LANGUAGES: dict[str, str] = {
    # Core languages that are guaranteed to be available in tree-sitter-language-pack
    "python": "python",
    "typescript": "typescript",
    "javascript": "javascript",
    "rust": "rust",
    "go": "go",
    "java": "java",
    "ruby": "ruby",
    "c": "c",
    "cpp": "cpp",
    # New programming languages
    "php": "php",
    "csharp": "csharp",
    "kotlin": "kotlin",
    "swift": "swift",
    "scala": "scala",
    "dart": "dart",
    "haskell": "haskell",
    "julia": "julia",
    "erlang": "erlang",
    "ocaml": "ocaml",
    "lua": "lua",
    "r": "r",
    "perl": "perl",
    "verilog": "verilog",
    "zig": "zig",
    "bash": "bash",
    "objectivec": "objc",
    "agda": "agda",
    "hack": "hack",
    # Markup/Config languages
    "json": "json",
    "yaml": "yaml",
    "toml": "toml",
    "html": "html",
    "css": "css",
    "markdown": "markdown",
    "hcl": "hcl",
}

# Languages implemented with native parsers / regex instead of tree-sitter.
_NATIVE_LANGUAGES: frozenset[str] = frozenset(
    {
        "json",
        "yaml",
        "toml",
        "html",
        "css",
        "markdown",
        "hcl",
    }
)

# Cache for language availability checks
_language_available_cache: dict[str, bool] = {}
_language_unavailable_logged: set[str] = set()


def reset_language_availability_cache() -> None:
    """Clear cached availability verdicts (tests and long-lived workers)."""
    _language_available_cache.clear()
    _language_unavailable_logged.clear()


def is_language_extractable(language: str) -> bool:
    """True when a registered extractor class exists for *language*."""
    lang = language.lower()
    if lang in _NATIVE_LANGUAGES:
        return True
    if not _LANG_TO_CLASS:
        _build_class_map()
    return lang in _LANG_TO_CLASS


def is_language_available(language: str) -> bool:
    """
    Check if a language parser is available via tree-sitter-language-pack.

    This function provides graceful degradation - it checks if the language
    parser can be loaded and caches the result for performance.

    Args:
        language: The language identifier (e.g., "python", "php", "json")

    Returns:
        True if the language parser is available, False otherwise.
    """
    language = language.lower()

    # Native-parsed formats do not depend on tree-sitter availability.
    if language in _NATIVE_LANGUAGES:
        _language_available_cache[language] = True
        return True

    # Check cache first (both positive and negative verdicts are cached so
    # unextractable names never repeat the exception/warning per file).
    if language in _language_available_cache:
        return _language_available_cache[language]

    # Get the tree-sitter identifier for this language
    ts_identifier = _TREE_SITTER_LANGUAGES.get(language, language)

    try:
        get_language(ts_identifier)
        _language_available_cache[language] = True
        _logger.debug("language_available", lang=language, ts_identifier=ts_identifier)
        return True
    except Exception as e:
        _language_available_cache[language] = False
        if language not in _language_unavailable_logged:
            _language_unavailable_logged.add(language)
            _logger.warning(
                "language_not_available",
                lang=language,
                ts_identifier=ts_identifier,
                error=str(e),
            )
        else:
            _logger.debug(
                "language_not_available_cached",
                lang=language,
                ts_identifier=ts_identifier,
            )
        return False


# Human-readable language name → extractor class (populated on first import).
_LANG_TO_CLASS: dict[str, Callable[[], ASTExtractor]] = {}


def _build_class_map() -> None:
    """Lazily import and register all extractor classes."""
    # Import markup/config extractors with custom logic (not tree-sitter based)
    from batho.modules.extraction.submodules.languages.css import CSSExtractor
    from batho.modules.extraction.submodules.languages.hcl import HCLExtractor
    from batho.modules.extraction.submodules.languages.html import HTMLExtractor
    from batho.modules.extraction.submodules.languages.json import JSONExtractor
    from batho.modules.extraction.submodules.languages.markdown import MarkdownExtractor
    from batho.modules.extraction.submodules.languages.toml import TOMLExtractor
    from batho.modules.extraction.submodules.languages.yaml import YAMLExtractor

    from ._queries import TREE_SITTER_QUERIES
    from .factory import ConfigurableExtractor

    # Register ConfigurableExtractor for all tree-sitter languages.
    # IMPORTANT: pass the tree-sitter identifier (from _TREE_SITTER_LANGUAGES),
    # not the language name, so e.g. "objectivec" maps to tree-sitter's "objc".
    for lang in TREE_SITTER_QUERIES:
        ts_id = _TREE_SITTER_LANGUAGES.get(lang, lang)
        query = TREE_SITTER_QUERIES[lang]
        _LANG_TO_CLASS[lang] = lambda ts=ts_id, q=query: ConfigurableExtractor(ts, q)

    # Register markup/config extractors with custom logic
    _LANG_TO_CLASS.update(
        {
            "json": JSONExtractor,
            "yaml": YAMLExtractor,
            "toml": TOMLExtractor,
            "html": HTMLExtractor,
            "css": CSSExtractor,
            "markdown": MarkdownExtractor,
            "hcl": HCLExtractor,
        }
    )


# Instance cache — each language extractor is a stateless singleton.
_instances: dict[str, ASTExtractor] = {}

# Global parsing config (set by the caller before getting extractors)
_parsing_config: dict[str, Any] = {}


def set_parsing_config(config: dict[str, Any]) -> None:
    """
    Set the global parsing configuration for all extractors.

    This should be called before any extractors are instantiated.
    If extractors are already cached, their parsing config is updated
    in-place via ``set_parsing_config()``.

    Args:
        config: Parsing configuration dict with keys:
            - error_recovery: bool (default True)
            - partial_parsing: bool (default False)
            - skip_comments: bool (default False)
            - extract_parameters: bool (default False)
            - extract_type_parameters: bool (default False)
    """
    global _parsing_config
    _parsing_config = config
    # Update already-cached extractor instances with the new config
    for extractor in _instances.values():
        if hasattr(extractor, "set_parsing_config"):
            extractor.set_parsing_config(config)


def get_parsing_config() -> dict[str, Any]:
    """Get the current global parsing configuration."""
    return _parsing_config


def _get_extractor_instance(language: str) -> ASTExtractor | None:
    """
    Internal function to get or create a cached extractor instance.

    This consolidates the logic from get_extractor() and get_extractor_for_language()
    to avoid code duplication.

    Args:
        language: Language identifier (e.g., "python", "php", "json")

    Returns:
        A singleton extractor instance, or ``None`` if the language is not
        supported or the parser is not available.
    """
    # Unextractable names have no class; reject them before probing the
    # tree-sitter pack so they cannot log availability warnings per file.
    if not is_language_extractable(language):
        _logger.debug(
            "get_extractor_no_class",
            lang=language,
        )
        return None

    # Check if language parser is available (graceful degradation)
    if not is_language_available(language):
        _logger.debug(
            "get_extractor_language_not_available",
            lang=language,
        )
        return None

    if language not in _instances:
        if not _LANG_TO_CLASS:
            _build_class_map()

        extractor_factory = _LANG_TO_CLASS.get(language)
        if extractor_factory is None:
            _logger.debug(
                "get_extractor_no_class",
                lang=language,
            )
            return None
        # Extractor factory is either a class or a callable that returns an instance
        extractor = extractor_factory()
        # Pass parsing_config if the extractor supports it
        if hasattr(extractor, "set_parsing_config"):
            extractor.set_parsing_config(_parsing_config)
        _instances[language] = extractor

    return _instances[language]


def get_extractor(extension: str) -> ASTExtractor | None:
    """
    Return a cached :class:`~batho.modules.extraction.extractor.ASTExtractor` instance
    for the given file *extension*, or ``None`` if the extension is not supported
    or the language parser is not available.

    This function provides graceful degradation - it checks if the language
    parser is available before attempting to instantiate the extractor.

    Args:
        extension: Lowercase file extension **including** the leading dot,
                   e.g. ``".py"``, ``".ts"``, ``".cpp"``.

    Returns:
        A singleton extractor instance, or ``None`` for unsupported extensions
        or unavailable language parsers.

    Examples::

        >>> get_extractor(".py")
        <ConfigurableExtractor language='python'>
        >>> get_extractor(".xyz")
        None
        >>> get_extractor(".php")  # if tree-sitter-php not installed
        None
    """
    ext = extension.lower()
    lang = _EXT_TO_LANG.get(ext)
    if lang is None:
        return None

    return _get_extractor_instance(lang)


def get_extractor_for_language(language: str) -> ASTExtractor | None:
    """
    Return an extractor instance for a given language name.

    Unlike get_extractor() which uses file extension, this function directly
    looks up the language by name. Useful when language is already detected.

    Args:
        language: Language identifier (e.g., "python", "php", "json")

    Returns:
        A singleton extractor instance, or ``None`` if the language is not
        supported or the parser is not available.
    """
    return _get_extractor_instance(language)


def get_language_for_extension(extension: str) -> str | None:
    """
    Get the language name for a file extension.

    Args:
        extension: Lowercase file extension including the leading dot.

    Returns:
        Language name string, or None if extension is not recognized.
    """
    return _EXT_TO_LANG.get(extension.lower())


def get_extensions_for_language(language: str) -> list[str]:
    """
    Get all file extensions associated with a language.

    Args:
        language: Language identifier (e.g., "python", "javascript")

    Returns:
        List of file extensions (including leading dots) for the language.
    """
    return [ext for ext, lang in _EXT_TO_LANG.items() if lang == language]


# ---------------------------------------------------------------------------
# Read-only public views
# ---------------------------------------------------------------------------

#: Immutable view of the extension → language name mapping.
_EXT_TO_LANG_VIEW: Mapping[str, str] = MappingProxyType(dict(_EXT_TO_LANG))

REGISTRY: Mapping[str, str] = _EXT_TO_LANG_VIEW


def ext_to_lang() -> Mapping[str, str]:
    """Return the immutable extension → language mapping."""
    return _EXT_TO_LANG_VIEW
