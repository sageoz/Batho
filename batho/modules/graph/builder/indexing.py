"""batho/modules/graph/builder/indexing.py — single-file indexing and cache accessors.

Owns ``index_file``, reconstruction delegation, cache statistics, and the
indexer's public read-only state accessors.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, Relationship
from batho.modules.graph.builder.build_context import resolve_runtime_config
from batho.modules.storage.cache.unified_cache import build_ast_cache_variant
from batho.utils.file_io import read_file_bytes
from batho.utils.hash import compute_bytes_hash

if TYPE_CHECKING:
    from batho.core.schemas import FileSnapshot
    from batho.modules.extraction.extractor import ASTExtractor


class IndexingMixin:
    """Single-file indexing, reconstruction, and cache statistics surface."""

    logger: Any
    _root: Path | None
    _cache: Any
    _indexed_files: list[str]
    _unindexed_files: list[tuple[str, str]]
    _keep_nodes: set[str]
    _bsg_rules_fingerprint: str
    _bsg_fail_on_rule_error: bool

    def get_unindexed_files(self) -> list[tuple[str, str]]:
        """Return list of files that could not be indexed (no extractor available).

        Returns:
            List of tuples (absolute_path, relative_path) for unindexed files.
        """
        return list(self._unindexed_files)

    def clear_unindexed_files(self) -> None:
        """Clear the list of unindexed files."""
        self._unindexed_files.clear()

    def get_file_snapshot(self, path_or_rel: str) -> FileSnapshot | None:
        """Expose file snapshot from the unified cache."""
        if hasattr(self, "_cache") and self._cache is not None:
            return self._cache.get_file_snapshot(path_or_rel)
        return None

    def get_indexed_files(self) -> list[str]:
        """Return absolute paths of files indexed by the latest graph build."""
        return list(self._indexed_files)

    def get_precompiled_hashes(self) -> dict[str, str]:
        """Return the latest build's absolute-path -> content-hash map."""
        return dict(getattr(self, "_precompiled_hashes", {}) or {})

    def invalidate_ast_cache(self, paths: list[str] | None = None) -> None:
        """Clear cached AST entries for the given paths (or all when empty)."""
        cache = getattr(self, "_cache", None)
        if cache is None:
            return
        if not paths:
            cache.clear_ast_cache()
            return
        for path in paths:
            cache.delete_ast_by_path(path)

    def index_file(
        self,
        filepath: str,
        extractor: ASTExtractor,
        max_file_size_kb: int | None = None,
        include_gaps: bool = False,
    ) -> tuple[list[Entity], list[Relationship]]:
        """
        Index a single file on-demand (used by the MCP `index_file` tool).

        Always re-parses; updates the cache entry.

        Args:
            filepath: Absolute path to the file.
            extractor: Language-specific ASTExtractor instance.
            max_file_size_kb: Skip if file exceeds this size.
            include_gaps: When True, emit SYNTAX_GLUE entities for full byte coverage.

        Returns:
            (entities, relationships)
        """
        configured_max_file_size_kb = (
            max_file_size_kb
            if max_file_size_kb is not None
            else resolve_runtime_config(getattr(self, "_root", None))["indexer"][
                "max_file_size_kb"
            ]
        )

        content = read_file_bytes(
            filepath, max_size_kb=configured_max_file_size_kb, detect_binary=True
        )
        if content is None:
            return [], []

        try:
            entities, rels = extractor.parse_file(
                filepath, content, include_gaps=include_gaps
            )
        except Exception as exc:
            self.logger.warning("index_file_failed", filepath=filepath, error=str(exc))
            return [], []

        # Apply BSG rules per-file before caching — entities must carry rule
        # metadata when written under a rules-keyed cache variant (matches
        # the parallel worker path semantics in extraction/pipeline.py).
        bsg_rules = self._bsg_rules()
        if bsg_rules:
            try:
                from batho_plugin.rule_engine import (
                    RuleApplicationError,
                    apply_bsg_rules_to_entities,
                )

                entities, _ = apply_bsg_rules_to_entities(
                    entities=entities,
                    relationships=rels,
                    rules=bsg_rules,
                    root_path=(
                        str(self._root)
                        if self._root is not None
                        else str(Path(filepath).parent)
                    ),
                    file_path=filepath,
                    fail_on_rule_error=self._bsg_fail_on_rule_error,
                )
            except RuleApplicationError:
                raise
            except Exception as exc:
                self.logger.warning(
                    "bsg_rules_failed", filepath=filepath, error=str(exc)
                )

        # Cache the extracted entities if cache is enabled
        bsg_cache_cfg = (
            resolve_runtime_config(getattr(self, "_root", None))
            .get("bsg", {})
            .get("cache", {})
        )
        if bsg_cache_cfg.get("enabled"):
            try:
                stat_info = Path(filepath).stat()
                mtime = stat_info.st_mtime
                size = stat_info.st_size
                content_hash = compute_bytes_hash(content)
                ttl_days = bsg_cache_cfg.get("ttl_days", 30)
                self._cache.set_ast(
                    filepath,
                    content_hash,
                    entities,
                    rels,
                    mtime,
                    size,
                    ttl_days,
                    variant=build_ast_cache_variant(
                        include_gaps=include_gaps,
                        parsing_config=self._effective_parsing_config(),
                        rules_fingerprint=self._bsg_rules_fingerprint,
                        plugin_fingerprint=getattr(
                            self, "_plugin_cache_fingerprint", ""
                        ),
                    ),
                )
            except OSError as exc:
                self.logger.debug(
                    "ast_cache_write_failed", filepath=filepath, error=str(exc)
                )

        return entities, rels

    def reconstruct_file(
        self,
        file_path: str,
        entities: list[Entity] | None = None,
        original_hash: str | None = None,
        original_content: str | None = None,
    ) -> Any:
        """
        Reconstruct a file from its BSG entities.

        If *entities* is None, entities are looked up from the last built
        graph via :meth:`entities_by_file`.

        Args:
            file_path: Path to the file to reconstruct.
            entities: Optional explicit entity list.  If omitted, resolved
                      from the internal graph.
            original_hash: Optional expected SHA256 hash.
            original_content: Optional original content string.

        Returns:
            A ``ReconstructionResult``.

        Raises:
            ReconstructionError: If entities are missing or invalid.
            IntegrityError: If hash verification fails.
        """
        from batho.modules.graph.reconstructor.reconstructor import FileReconstructor

        reconstructor = FileReconstructor()

        # Resolve entities from the in-memory graph if not provided
        if entities is None and hasattr(self, "_graph"):
            entities = list(self._graph.entities_by_file(file_path))

        result = reconstructor.reconstruct_file(
            file_path=file_path,
            entities=entities or [],
            original_hash=original_hash,
            original_content=original_content,
        )
        self._last_reconstruction = result
        return result

    def invalidate(self, filepath: str) -> None:
        """Force re-parse of filepath on the next build_graph call."""
        self._cache.delete_ast_by_path(filepath)

    def stats(self) -> dict[str, int]:
        """Return cache statistics."""
        cache_stats = self._cache.get_stats()
        return {"cached_files": cache_stats["ast_entry_count"]}

    def get_cache_stats(self) -> dict[str, Any]:
        """Get detailed cache statistics for monitoring."""
        return self._cache.get_stats()

    def mark_keep_node(self, node_id: str) -> None:
        """Mark a node to be preserved during orphan pruning."""
        self._keep_nodes.add(node_id)
