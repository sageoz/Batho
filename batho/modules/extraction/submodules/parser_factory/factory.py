"""batho/modules/extraction/submodules/parser_factory/factory.py — Configurable extractor builder."""

from __future__ import annotations

from typing import Any

from batho.modules.extraction.extractor import ASTExtractor


class ConfigurableExtractor(ASTExtractor):
    """ASTExtractor whose language name and SCM query are supplied at construction."""

    def __init__(
        self,
        language: str,
        query_source: str,
        parsing_config: dict[str, Any] | None = None,
    ) -> None:
        """Initialize a configurable extractor.

        Args:
            language: Language identifier for tree-sitter-language-pack.
            query_source: Tree-sitter SCM query string.
            parsing_config: Optional parsing config dict.
        """
        self._query: str = query_source
        super().__init__(language, parsing_config)

    def _query_source(self) -> str:
        """Return the configured query source."""
        return self._query


def create_extractor(
    language: str,
    query_source: str,
    parsing_config: dict[str, Any] | None = None,
) -> ASTExtractor:
    """Create an extractor instance for the given language and query source."""
    return ConfigurableExtractor(language, query_source, parsing_config)
