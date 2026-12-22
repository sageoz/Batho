"""
batho/modules/extraction/pipeline.py — Multiprocessing pipeline for parallel file processing.

Replaces ThreadPoolExecutor with multiprocessing.Pool to bypass Python's GIL
for CPU-bound tree-sitter parsing operations.

Features:
- Process file workers that instantiate their own tree-sitter parsers
- Chunk-based file processing for load balancing
- Error handling with retry logic
- Graceful degradation when multiprocessing unavailable
"""

from __future__ import annotations

import atexit
import os
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable, NamedTuple

import msgpack
import orjson

from batho.core.schemas import Entity, EntityType, FileSnapshot, Relationship
from batho.modules.extraction.extractor import ASTExtractor
from batho.modules.storage.cache.unified_cache import (
    BathoCache,
)
from batho.utils.file_io import read_file_bytes
from batho.utils.logging import configure_logging, get_logger
from batho.utils.memory_monitor import cap_workers_by_ram

logger = get_logger(__name__, component="pipeline")


class WorkerResult(NamedTuple):
    """Typed per-file extraction outcome returned by a pool worker."""

    filepath: str
    content_hash: str
    hollow_bytes: bytes
    rel_bytes: bytes
    agent_blob: bytes | None
    storage_blob: bytes | None
    global_manifest: list[dict[str, Any]]
    audit: dict[str, Any]
    hits: dict[str, Any]


class WorkerFailure(NamedTuple):
    """Typed non-extraction outcome for a candidate file.

    ``status`` is one of ``"opaque"`` (no extractor), ``"read_failed"``
    (unreadable or binary), or ``"parse_failed"`` (worker exception). Only
    read/parse failures count toward the extraction error total.
    """

    filepath: str
    status: str
    error: str = ""


_WORKER_LOGGING_INITIALIZED = False
_WORKER_CACHE: BathoCache | None = None
_WORKER_CACHE_KEY: tuple[str, str | None] | None = None
_WORKER_CACHE_CLOSE_REGISTERED = False
_WORKER_RULES_CACHE: list[Any] | None = None
_WORKER_FAIL_ON_RULE_ERROR: bool = False
_WORKER_PLUGIN_HOST: Any | None = None  # T22: PluginHost for stage dispatch (T11)
_WORKER_ROOT_PATH: str | None = None
_WORKER_ZSTD_COMPRESSOR: Any | None = None
_WORKER_HOOKS_METADATA: bool = False  # T33: plugins.telemetry.hooks_metadata

# Language → package-manager name for the same-dir multi-manifest tiebreak
# (T3). Only managers that manifests actually produce are mapped.
# Compiled-in fallback for --no-plugins; language packs carry the canonical
# ``lang_to_manager`` data (spec §7.4).
_LANG_TO_MANAGER: dict[str, str] = {
    "python": "pip",
    "javascript": "npm",
    "typescript": "npm",
    "rust": "cargo",
    "go": "go",
    "java": "maven",
}


def _canonical_relative_path(filepath: str, root_path: str | None) -> str:
    normalized = str(filepath).replace("\\", "/")
    if root_path:
        root_norm = str(root_path).replace("\\", "/").rstrip("/")
        prefix = root_norm + "/"
        if normalized.startswith(prefix):
            return normalized[len(prefix) :]
        try:
            return (
                Path(filepath)
                .resolve()
                .relative_to(Path(root_path).resolve())
                .as_posix()
            )
        except (ValueError, OSError):
            return normalized
    return normalized


def _lang_to_manager(lang: str) -> str | None:
    """Language-pack ``lang_to_manager`` lookup; engine map is the fallback."""
    try:
        from batho_plugin.runtime import get_active_plugin_host

        host = get_active_plugin_host()
    except Exception as exc:
        logger.debug("plugin_runtime_unavailable", error=str(exc))
        host = None
    if host is not None:
        try:
            manager = (host.get_map("lang_to_manager", language=lang) or {}).get(
                "manager"
            )
            if manager:
                return str(manager)
        except Exception as exc:
            logger.debug(
                "lang_to_manager_pack_lookup_failed", lang=lang, error=str(exc)
            )
    return _LANG_TO_MANAGER.get(lang)


def _package_for_file(
    filepath: str,
    pkg_map: dict[str, list[dict]] | None,
    dir_cache: dict[str, dict | None],
) -> dict | None:
    """Resolve the governing package identity for one file (T3).

    Nearest ancestor manifest dir wins; a dir hosting several manifests is
    disambiguated by the file's language → manager. Files outside every
    manifest dir get ``None`` → the extractor's ``batho local project
    0.0.0`` prefix. Memoized per directory — O(dirs), not O(files).
    """
    if not pkg_map:
        return None
    p = Path(filepath)
    dir_key = p.parent.as_posix() or "."
    if dir_key in dir_cache:
        return dir_cache[dir_key]

    from batho.modules.extraction.submodules.parser_factory.registry import (
        get_language_for_extension,
    )

    lang = get_language_for_extension(p.suffix.lower()) or ""
    manager = _lang_to_manager(lang)

    cur = p.parent
    result: dict | None = None
    while True:
        rel = cur.as_posix() or "."
        metas = pkg_map.get(rel)
        if metas:
            if manager:
                result = next(
                    (m for m in metas if m.get("manager") == manager),
                    metas[0],
                )
            else:
                result = metas[0]
            break
        if cur == cur.parent:  # reached "."
            break
        cur = cur.parent

    dir_cache[dir_key] = result
    return result


def _create_file_snapshot(
    filepath: str,
    content_hash: str,
    size: int,
    entities: list[Entity],
    cache: BathoCache,
) -> None:
    """Create and store a file snapshot for gap-based reconstruction."""
    _snap = FileSnapshot(
        file_path=filepath,
        file_hash=content_hash,
        file_size=size,
        encoding="utf-8",
        entity_ids=[e.id for e in entities],
        gap_sections=[
            {
                "byte_start": e.start_byte,
                "byte_end": e.end_byte,
                "raw_content": e.raw_content,
                "hash": e.content_hash or "",
            }
            for e in entities
            if e.type == EntityType.SYNTAX_GLUE and e.raw_content is not None
        ],
    )
    cache.set_file_snapshot(_snap)


def _update_cached_entity_file(
    entities: list[Entity],
    filepath: str,
) -> list[Entity]:
    """Update Entity.file to current filepath and recompute IDs on cache hit.

    When a file is renamed or copied, the cached entities retain the old file path,
    causing stale Entity.id (derived from file). This function updates the file
    path so IDs are recomputed correctly.

    Args:
        entities: Entities deserialized from cache (may have stale file path).
        filepath: Current file path (from current disk location).

    Returns:
        List of entities with updated file path and recomputed IDs.
    """
    if not entities:
        return entities

    updated_entities = []
    for entity in entities:
        if entity.file != filepath:
            updated_entities.append(entity._evolve(file=filepath))
        else:
            updated_entities.append(entity)

    return updated_entities


def _serialize_extraction_result(
    entities: list[Entity],
    relationships: list[Relationship],
    filepath: str,
    content_hash: str,
    zstd_compressor: Any,
) -> tuple[bytes, bytes, bytes, bytes, list[dict], dict[str, Any]]:
    """Serialize extraction results into compressed blobs for storage and graph materialization.

    Returns:
        Tuple of (hollow_bytes, rel_bytes, agent_blob, storage_blob, global_manifest, local_hits)
    """
    from batho.modules.storage.arrow_bundle.helpers import _minify_graph_payload

    entities = sorted(
        entities,
        key=lambda ent: (ent.start_byte, ent.start_line, ent.id),
    )
    entity_ids = {ent.id for ent in entities}
    canonical_entities: list[Entity] = []
    for ent in entities:
        if ent.is_contextual_stub:
            caller_scope = (ent.metadata or {}).get("caller_scope")
            canonical_parent = caller_scope if caller_scope in entity_ids else None
            if ent.parent_id != canonical_parent:
                ent = ent._evolve(parent_id=canonical_parent)
        canonical_entities.append(ent)
    entities = canonical_entities
    relationships = sorted(
        relationships,
        key=lambda rel: (
            rel.metadata.get("line_number", 0) if isinstance(rel.metadata, dict) else 0,
            rel.reference_start_byte if rel.reference_start_byte is not None else -1,
            rel.source_id,
            rel.target_id,
            str(rel.type),
        ),
    )

    # Build hollow topology for graph (excludes heavy raw_content/raw_bytes)
    hollow_topology: list[dict] = []
    for e in entities:
        if e.type != EntityType.SYNTAX_GLUE:
            node: dict = {
                "id": e.id,
                "name": e.name,
                "type": e.type.value,
                "file": filepath,
                "parent_id": e.parent_id,
                # T1: signature rides hollow topology so receiver-type
                # resolution can read param annotations / return types
                # (`svc: GraphService`, `-> GraphService`) at graph-build
                # time without raw_content.
                "signature": e.signature,
                # T1 position-aware assignment binding: stub.start_line must
                # be the real call-site line so Source 5 can order bindings
                # (latest assignment at or before the call wins).
                "start_line": e.start_line,
                "end_line": e.end_line,
            }
            # Preserve stub resolution metadata if present
            if e.is_contextual_stub:
                node["caller_scope"] = e.metadata.get("caller_scope")
                node["target_name"] = e.metadata.get("target_name")
                node["receiver_var"] = e.metadata.get("receiver_var")
                # Receiver-typing layer: `import x as y` alias map captured
                # at stub creation — the resolver consults it to type
                # receivers (`pa = pyarrow` → pa.array). Only present when
                # the file has aliased imports (bounds row size).
                if e.metadata.get("receiver_aliases"):
                    node["receiver_aliases"] = e.metadata["receiver_aliases"]
            # Preserve hierarchy metadata so _derive_hierarchy_relations can
            # create INHERITS/IMPLEMENTS edges after graph materialization
            # (e5b7c9d1: C# base_list and general extends/implements support).
            for _hier_key in ("bases", "extends", "implements"):
                _hier_val = e.metadata.get(_hier_key)
                if _hier_val:
                    node[_hier_key] = _hier_val
            # Export status must survive hollowing so orphan pruning keeps
            # exported entry symbols (ARCH-GRAPH-011).
            if e.metadata.get("is_exported"):
                node["is_exported"] = True
            hollow_topology.append(node)
    hollow_bytes = msgpack.packb(hollow_topology)

    # Precompile agent and storage views for persistence
    agent_entities = []
    for e in entities:
        if e.type == EntityType.SYNTAX_GLUE:
            continue
        agent_dict = e.to_dict(view="agent")
        agent_dict["content_hash"] = e.content_hash
        agent_entities.append(agent_dict)
    storage_entities = [e.to_dict(view="storage") for e in entities]
    agent_blob = zstd_compressor.compress(
        msgpack.packb(_minify_graph_payload({"entities": agent_entities}))
    )
    storage_blob = zstd_compressor.compress(
        msgpack.packb(_minify_graph_payload({"entities": storage_entities}))
    )

    rel_bytes = zstd_compressor.compress(
        msgpack.packb([r.to_dict() for r in relationships])
    )

    # Build global manifest of exported symbols
    global_manifest = [
        {"name": ent.name, "id": ent.id, "type": ent.type.value}
        for ent in entities
        if ent.metadata.get("is_exported")
    ]

    # Calculate local hits from entity metadata. Per-rule hit counts are
    # aggregated here — in the worker, where rule-applied `bsg.rules`
    # metadata still exists — because the hollow in-memory graph does not
    # carry entity metadata, so the parent cannot re-derive them.
    local_hits: dict[str, Any] = {"rules_applied": 0, "entities_tagged": 0}
    rules_applied_set: set[str] = set()
    rule_hits: dict[str, int] = {}
    for ent in entities:
        if ent.metadata and ent.metadata.get("bsg.rules"):
            local_hits["entities_tagged"] += 1
            for rule_name in ent.metadata["bsg.rules"]:
                rules_applied_set.add(rule_name)
                rule_hits[rule_name] = rule_hits.get(rule_name, 0) + 1
    local_hits["rules_applied"] = len(rules_applied_set)
    local_hits["rule_hits"] = rule_hits

    return (
        hollow_bytes,
        rel_bytes,
        agent_blob,
        storage_blob,
        global_manifest,
        local_hits,
    )


def _enrich_cached_entities(
    entities: list[Entity],
    content: bytes,
    filepath: str,
) -> list[Entity]:
    """Reconstruct raw content, content hash, raw bytes, whitespace and hierarchy
    for cached entities in a single pass using ``Entity._evolve()``.

    Because the AST cache (flat-file msgpack) stores entities in the *agent* view
    (no raw bytes), we re-derive all byte-level attributes from the current file
    content on every cache hit.  This keeps the cache compact while still
    providing full fidelity on cache hits.

    Args:
        entities: Entities deserialized from the AST cache (no raw_content).
        content: Current file content bytes (freshly read from disk).
        filepath: Repo-relative file path for warning messages.

    Returns:
        List of enriched Entity objects in the same order as ``entities``.
    """
    from batho.utils.hash import compute_bytes_hash

    if not content:
        return entities

    content_len = len(content)
    ws_set = b" \t\n\r"

    # ------------------------------------------------------------------
    # Step 1: Byte-level enrichment (raw_content / raw_bytes / content_hash)
    # ------------------------------------------------------------------
    raw_data: list[tuple[str, str | None, bytes | None]] = (
        []
    )  # (decoded, c_hash, raw_bytes)
    for entity in entities:
        start_byte = min(max(0, entity.start_byte), content_len)
        end_byte = min(max(start_byte, entity.end_byte), content_len)
        raw_bytes_slice = content[start_byte:end_byte]

        try:
            decoded_content = raw_bytes_slice.decode("utf-8", errors="strict")
            stored_raw_bytes: bytes | None = None
        except UnicodeDecodeError as exc:
            logger.warning(
                "utf8_decode_fallback_in_cache",
                filepath=filepath,
                context=f"cached entity {entity.name}",
                error=str(exc),
                bytes_length=len(raw_bytes_slice),
            )
            decoded_content = raw_bytes_slice.decode("utf-8", errors="replace")
            stored_raw_bytes = raw_bytes_slice

        c_hash = compute_bytes_hash(raw_bytes_slice)
        raw_data.append((decoded_content, c_hash, stored_raw_bytes))

    # ------------------------------------------------------------------
    # Step 2: Whitespace resolution and containment hierarchy (O(N log N))
    # ------------------------------------------------------------------
    leading_list: list[str] = [""] * len(entities)
    trailing_list: list[str] = [""] * len(entities)
    semantic_indices: list[int] = []

    for idx, entity in enumerate(entities):
        if entity.type != EntityType.SYNTAX_GLUE:
            semantic_indices.append(idx)

    # Initialize maps for all cases
    parent_map: dict[str, str] = {}
    children_map: dict[str, list[str]] = {}
    sorted_sem: list[int] = []

    if semantic_indices:
        # Sort by start_byte for linear whitespace limit computation
        sorted_sem = sorted(
            semantic_indices,
            key=lambda i: (entities[i].start_byte, -entities[i].end_byte),
        )

        # Build position arrays for O(1) neighbor lookup
        sorted_starts: list[int] = []
        sorted_ends: list[int] = []
        sorted_to_orig: list[int] = []
        for sorted_idx, orig_idx in enumerate(sorted_sem):
            e = entities[orig_idx]
            start = min(max(0, e.start_byte), content_len)
            end = min(max(start, e.end_byte), content_len)
            sorted_starts.append(start)
            sorted_ends.append(end)
            sorted_to_orig.append(orig_idx)

        # Compute leading whitespace in single left-to-right pass
        # For each entity, left limit is the previous entity's end (if before this start)
        leading_ws_bytes: list[bytes] = [b""] * len(entities)
        for sorted_idx, orig_idx in enumerate(sorted_sem):
            start_byte = sorted_starts[sorted_idx]

            # Find left limit: previous entity that ends before this starts
            limit_left = 0
            if sorted_idx > 0:
                prev_end = sorted_ends[sorted_idx - 1]
                if prev_end <= start_byte:
                    limit_left = prev_end

            i = start_byte - 1
            while i >= limit_left and content[i] in ws_set:
                i -= 1
            leading_bytes = content[i + 1 : start_byte]
            leading_ws_bytes[orig_idx] = leading_bytes
            leading_list[orig_idx] = leading_bytes.decode("utf-8", errors="replace")

        # Compute trailing whitespace in single right-to-left pass
        # For each entity, right limit is next entity's start minus its leading ws
        for sorted_idx in range(len(sorted_sem) - 1, -1, -1):
            orig_idx = sorted_to_orig[sorted_idx]
            end_byte = sorted_ends[sorted_idx]

            # Find right limit: next entity's effective start (start - leading_ws)
            limit_right = content_len
            if sorted_idx < len(sorted_sem) - 1:
                next_orig_idx = sorted_to_orig[sorted_idx + 1]
                next_start = sorted_starts[sorted_idx + 1]
                next_leading_len = len(leading_ws_bytes[next_orig_idx])
                next_effective_start = next_start - next_leading_len
                if next_effective_start >= end_byte:
                    limit_right = next_effective_start

            j = end_byte
            while j < limit_right and content[j] in ws_set:
                j += 1
            trailing_list[orig_idx] = content[end_byte:j].decode(
                "utf-8", errors="replace"
            )

    # Containment hierarchy via monotonic stack (reuse sorted_sem from above)
    # sorted_sem is already sorted by (start_byte, -end_byte), or empty if no semantic entities
    stack: list[int] = []

    for idx in sorted_sem:
        e = entities[idx]
        while stack:
            anc = entities[stack[-1]]
            if anc.start_byte <= e.start_byte and e.end_byte <= anc.end_byte:
                break
            stack.pop()
        if stack:
            parent_e = entities[stack[-1]]
            parent_map[e.id] = parent_e.id
            children_map.setdefault(parent_e.id, []).append(e.id)
        stack.append(idx)

    # ------------------------------------------------------------------
    # Step 3: Single _evolve() call per entity — one reconstruction pass
    # ------------------------------------------------------------------
    result: list[Entity] = []
    for idx, entity in enumerate(entities):
        decoded_content, c_hash, stored_raw_bytes = raw_data[idx]

        if entity.type == EntityType.SYNTAX_GLUE:
            result.append(
                entity._evolve(
                    raw_content=decoded_content,
                    content_hash=c_hash,
                    raw_bytes=stored_raw_bytes,
                    leading_whitespace="",
                    trailing_whitespace="",
                    children_order=[],
                )
            )
            continue

        p_id = entity.parent_id or parent_map.get(entity.id)
        c_order = children_map.get(entity.id, [])
        leading = leading_list[idx]
        trailing = trailing_list[idx]

        result.append(
            entity._evolve(
                raw_content=decoded_content,
                content_hash=c_hash,
                raw_bytes=stored_raw_bytes,
                leading_whitespace=leading,
                trailing_whitespace=trailing,
                parent_id=p_id,
                children_order=c_order,
            )
        )

    return result


def _trim_result_blobs(result: WorkerResult) -> WorkerResult:
    """Drop heavy precompiled blob payloads after streaming via callback."""
    if not isinstance(result, WorkerResult):
        result = WorkerResult(*result)
    return result._replace(agent_blob=None, storage_blob=None)


def _close_worker_cache() -> None:
    """Close the process-local worker cache and clear it (idempotent)."""
    global _WORKER_CACHE, _WORKER_CACHE_KEY
    cache = _WORKER_CACHE
    _WORKER_CACHE = None
    _WORKER_CACHE_KEY = None
    if cache is None:
        return
    close = getattr(cache, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            logger.warning("worker_cache_close_failed", error=str(exc))


def _process_file_worker_wrapper(
    args: tuple,
) -> tuple[str, WorkerResult | WorkerFailure]:
    """Wrapper function to unpack arguments for pool map worker.

    Returns ``(filepath, result)`` so the parent can attribute progress to a
    specific candidate even when the worker returns a typed failure outcome.
    """
    return (args[1], process_file_single_pass_worker(*args))


def _initialize_worker(
    log_config: dict[str, Any] | None,
    cache_path: str | None,
    root_path: str | None = None,
    rules_config: dict[str, Any] | None = None,
    ast_cache_dir: str | None = None,
    parsing_config: dict[str, Any] | None = None,
    plugin_host: Any = None,
    preloaded_rules: list[Any] | None = None,
) -> None:
    """Apply configured logging, initialize cache, and pre-load BSG rules once per worker process."""
    global _WORKER_LOGGING_INITIALIZED, _WORKER_CACHE, _WORKER_CACHE_KEY, _WORKER_CACHE_CLOSE_REGISTERED, _WORKER_RULES_CACHE, _WORKER_FAIL_ON_RULE_ERROR, _WORKER_PLUGIN_HOST, _WORKER_ROOT_PATH, _WORKER_ZSTD_COMPRESSOR, _WORKER_HOOKS_METADATA

    import gc

    gc.set_threshold(50000, 50, 50)

    # T02: Propagate parsing config (extract_parameters, extract_type_parameters, etc.)
    # to worker processes so the registry's extractor instances honor config flags.
    if parsing_config is not None:
        from batho.modules.extraction.submodules.parser_factory.registry import (
            set_parsing_config,
        )

        set_parsing_config(parsing_config)

    if not _WORKER_LOGGING_INITIALIZED:
        try:
            configure_logging(log_config or {})
        except Exception as exc:
            logger.warning("worker_logging_config_failed", error=str(exc))
        _WORKER_LOGGING_INITIALIZED = True

    if not _WORKER_CACHE_CLOSE_REGISTERED:
        atexit.register(_close_worker_cache)
        _WORKER_CACHE_CLOSE_REGISTERED = True

    if cache_path is None:
        if _WORKER_CACHE is not None:
            _close_worker_cache()
    else:
        requested_cache_key = (
            str(cache_path),
            str(Path(ast_cache_dir)) if ast_cache_dir else None,
        )
        if _WORKER_CACHE is None or _WORKER_CACHE_KEY != requested_cache_key:
            if _WORKER_CACHE is not None:
                _close_worker_cache()
            try:
                ast_dir = Path(ast_cache_dir) if ast_cache_dir else None
                _WORKER_CACHE = BathoCache(
                    cache_path=cache_path,
                    ast_cache_dir=ast_dir,
                )
                _WORKER_CACHE_KEY = requested_cache_key
            except Exception as exc:
                logger.warning(
                    "worker_cache_init_failed", cache_path=cache_path, error=str(exc)
                )

    # Worker ambient state must come from initargs, not the process context:
    # the pool is spawn-based, so set_active_root / get_config_cached would
    # otherwise resolve the parent's cwd — the wrong repo when --root differs.
    # Rebind on every call so a reused serial-process run can't leak a stale
    # root (or its config cache) into this run's hook contexts.
    if root_path:
        _WORKER_ROOT_PATH = root_path
        try:
            from batho.core.config.loader import set_active_root

            set_active_root(Path(root_path))
        except Exception as exc:
            logger.debug("worker_active_root_bind_failed", error=str(exc))

    _WORKER_FAIL_ON_RULE_ERROR = bool(
        (rules_config or {}).get("fail_on_rule_error", False)
    )

    if preloaded_rules is not None:
        _WORKER_RULES_CACHE = preloaded_rules
    elif root_path and rules_config and _WORKER_RULES_CACHE is None:
        try:
            from batho_plugin.rule_engine import load_effective_rules

            _WORKER_RULES_CACHE, _ = load_effective_rules(
                rules_config, Path(root_path), quiet=True
            )
        except Exception as exc:
            logger.warning("worker_bsg_rules_init_failed", error=str(exc))

    # T22: preloaded PluginHost for stage dispatch (T11) — dispatched per
    # file below in the worker loop. An empty host (--no-plugins) binds as
    # None so extractor call sites take their compiled-in fallbacks; the
    # binding rebinds whenever a different host arrives because the serial
    # path reuses this process across runs — a previous run's plugins must
    # never leak into the next run.
    _active = (
        plugin_host
        if plugin_host is not None and getattr(plugin_host, "plugin_ids", None)
        else None
    )
    if _WORKER_PLUGIN_HOST is not _active:
        _WORKER_PLUGIN_HOST = _active
        try:
            from batho_plugin.runtime import set_active_plugin_host

            set_active_plugin_host(_active)
        except Exception as exc:
            logger.warning("worker_plugin_host_bind_failed", error=str(exc))
        # Pack sets are per-host — a rebound host invalidates the cached
        # (language → builtins/noise) pairs from the previous run. A failed
        # clear would bind the new host to stale pack data — log it.
        try:
            from batho.modules.extraction import extractor as _extractor_mod

            _extractor_mod._PRUNE_PACK_SETS_CACHE.clear()
        except Exception as exc:
            logger.warning("worker_prune_pack_cache_clear_failed", error=str(exc))

    # T33: bsg.hooks provenance stamping is debug-gated
    # (plugins.telemetry.hooks_metadata, spec §6.2 E2). Resolved once per
    # worker — config is process-frozen for a run.
    try:
        from batho.core.config import get_config_for_root

        _plugins_cfg = (
            get_config_for_root(root_path).get("plugins", {}) or {} if root_path else {}
        )
        _WORKER_HOOKS_METADATA = bool(
            (_plugins_cfg.get("telemetry") or {}).get("hooks_metadata", False)
        )
    except Exception as exc:
        logger.debug("worker_hooks_metadata_read_failed", error=str(exc))
        _WORKER_HOOKS_METADATA = False

    # Initialize zstd compressor once per worker for reuse across files
    if _WORKER_ZSTD_COMPRESSOR is None:
        try:
            import zstandard as zstd

            _WORKER_ZSTD_COMPRESSOR = zstd.ZstdCompressor(level=3)
        except Exception as exc:
            logger.warning("worker_zstd_init_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Worker function (must be picklable for multiprocessing)
# ---------------------------------------------------------------------------


def process_file_single_pass_worker(
    file_path: Path,
    filepath: str,
    current_mtime: float,
    size: int,
    cache_enabled: bool,
    cache_path: str | None,
    ttl_days: int,
    max_file_size_kb: int,
    cache_variant: str | None = None,
    index_id: str | None = None,
    include_gaps: bool = False,
    package: dict | None = None,
    rules_config: dict[str, Any] | None = None,
    root_path: str | None = None,
    ast_cache_dir: str | None = None,
) -> WorkerResult | WorkerFailure:
    """
    Worker function for parallel single-pass extraction.
    Returns a :class:`WorkerResult` on success or a typed
    :class:`WorkerFailure` (``opaque`` / ``read_failed`` / ``parse_failed``).
    - hollow_bytes: lightweight topology for graph (no raw_content/raw_bytes)
    - agent_blob: precompiled agent view for persistence
    - storage_blob: precompiled storage view for persistence
    - file_security_audit: per-file BSG audit fragment (empty dict if no rules applied)
    - local_hits: dict with keys "rules_applied" and "entities_tagged"
    """
    global _WORKER_CACHE, _WORKER_CACHE_KEY, _WORKER_ZSTD_COMPRESSOR, _WORKER_CACHE_CLOSE_REGISTERED

    try:
        import zstandard as zstd

        from batho.core.schemas import PackageMetadata
        from batho.utils.hash import compute_bytes_hash

        # Use worker-initialized compressor or create one if not available
        if _WORKER_ZSTD_COMPRESSOR is not None:
            zstd_compressor = _WORKER_ZSTD_COMPRESSOR
        else:
            zstd_compressor = zstd.ZstdCompressor(level=3)

        content = read_file_bytes(
            filepath, max_size_kb=max_file_size_kb, detect_binary=True
        )
        if content is None:
            return WorkerFailure(
                filepath, "read_failed", "read_file_bytes returned None"
            )

        content_hash = compute_bytes_hash(content)

        cache = None
        if cache_enabled:
            if _WORKER_CACHE is not None:
                cache = _WORKER_CACHE
            elif cache_path is not None:
                ast_dir = Path(ast_cache_dir) if ast_cache_dir else None
                cache = BathoCache(
                    cache_path=cache_path,
                    ast_cache_dir=ast_dir,
                )
                _WORKER_CACHE = cache
                _WORKER_CACHE_KEY = (
                    str(cache_path),
                    str(ast_dir) if ast_dir else None,
                )
                if not _WORKER_CACHE_CLOSE_REGISTERED:
                    atexit.register(_close_worker_cache)
                    _WORKER_CACHE_CLOSE_REGISTERED = True

        # Check AST cache for existing entities and relationships
        if cache_enabled and cache is not None:
            cached_result = cache.get_ast(filepath, content_hash, cache_variant)
            if cached_result is not None:
                cached_entities, cached_relationships = cached_result

                # Update entity file path to current location (handles renames/copies)
                cached_entities = _update_cached_entity_file(cached_entities, filepath)

                # Enrich cached entities with raw contents sliced from file bytes
                cached_entities = _enrich_cached_entities(
                    cached_entities, content, filepath
                )

                # Stamp index_id on cached entities if provided
                if index_id:
                    cached_entities = [
                        e._evolve(
                            metadata={
                                **dict(e.metadata or {}),
                                "bsg.index_id": index_id,
                            }
                        )
                        for e in cached_entities
                    ]

                # Create file snapshot on cache hit when include_gaps is enabled.
                if include_gaps and cached_entities:
                    existing_snapshot = cache.get_file_snapshot(filepath)
                    if existing_snapshot is None:
                        _create_file_snapshot(
                            filepath, content_hash, len(content), cached_entities, cache
                        )

                # Serialize extraction results using shared helper
                (
                    hollow_bytes,
                    rel_bytes,
                    agent_blob,
                    storage_blob,
                    global_manifest,
                    local_hits,
                ) = _serialize_extraction_result(
                    cached_entities,
                    cached_relationships,
                    filepath,
                    content_hash,
                    zstd_compressor,
                )

                local_hits["rules_loaded"] = (
                    len(_WORKER_RULES_CACHE) if _WORKER_RULES_CACHE else 0
                )
                return WorkerResult(
                    filepath,
                    content_hash,
                    hollow_bytes,
                    rel_bytes,
                    agent_blob,
                    storage_blob,
                    global_manifest,
                    {},
                    local_hits,
                )

        # Cache miss or cache disabled - parse the file
        from batho.modules.extraction.submodules.parser_factory.detector import (
            default_detector,
        )
        from batho.modules.extraction.submodules.parser_factory.registry import (
            get_extractor as _registry_get_extractor,
        )

        suffix = file_path.suffix.lower()
        file_extractor: ASTExtractor | object | None = default_detector.get_extractor(
            file_path, content
        ) or _registry_get_extractor(suffix)
        if file_extractor is None:
            if cache_enabled and cache is not None:
                _snap = FileSnapshot.create_opaque(
                    file_path=filepath,
                    content=content,
                    file_size=len(content),
                )
                cache.set_file_snapshot(_snap)
            return WorkerFailure(filepath, "opaque", "no_extractor")

        if not isinstance(file_extractor, ASTExtractor):
            return WorkerFailure(filepath, "opaque", "extractor_not_ast")

        pkg = PackageMetadata.from_dict(package) if package else None
        entities, relationships = file_extractor.parse_file(
            filepath,
            content,
            index_id=index_id,
            include_gaps=include_gaps,
            package=pkg,
        )

        # T11: plugin stage dispatch (per-file stages, canonical order).
        # Hooks mutate entity metadata in place; with no host (or no-op
        # hooks) behavior is byte-identical to the pre-plugin engine.
        # AST-alive stages (ON_COMMENT_CLASSIFY / ON_PROPERTY_CLASSIFY)
        # already ran inside parse_file — the tree is dead at this level, so
        # only ON_POST_ENTITIES dispatches here. Provenance marks recorded by
        # the in-parse dispatch arrive via file_extractor._last_hook_marks.
        if _WORKER_PLUGIN_HOST is not None:
            try:
                from batho_plugin import PluginContext, Stage

                _ctx = PluginContext(
                    file_path=filepath,
                    root_path=Path(_WORKER_ROOT_PATH or "."),
                    language=getattr(file_extractor, "_language_name", None),
                    source_bytes=content,
                    entities=list(entities),
                )
                # Merge marks recorded by the in-parse dispatch (same Entity
                # objects → same id() keys; post_entities marks union in via
                # setdefault below).
                _ctx.hook_marks.update(
                    getattr(file_extractor, "_last_hook_marks", None) or {}
                )
                _WORKER_PLUGIN_HOST.dispatch(Stage.ON_POST_ENTITIES, _ctx)

                # T33: bsg.hooks provenance (E2, spec §6.2) — debug-gated by
                # plugins.telemetry.hooks_metadata. The stamp lives in SDK
                # code so the bsg.* namespace stays plugin-owned.
                if _WORKER_HOOKS_METADATA and _ctx.hook_marks:
                    _ctx.apply_hook_marks()
            except Exception as exc:
                logger.warning(
                    "worker_plugin_dispatch_failed", filepath=filepath, error=str(exc)
                )

        # Apply BSG rules per-file in parallel (before serialization)
        file_security_audit: dict[str, Any] = {}
        local_hits = {"rules_applied": 0, "entities_tagged": 0, "rules_loaded": 0}
        file_rule_perf: dict[str, dict[str, int]] = {}
        if _WORKER_RULES_CACHE:
            try:
                from batho_plugin.rule_engine import (
                    RuleApplicationError,
                    apply_bsg_rules_to_entities,
                )

                entities, file_security_audit = apply_bsg_rules_to_entities(
                    entities=entities,
                    relationships=relationships,
                    rules=_WORKER_RULES_CACHE,
                    root_path=_WORKER_ROOT_PATH or str(file_path.parent),
                    file_path=filepath,
                    fail_on_rule_error=_WORKER_FAIL_ON_RULE_ERROR,
                    perf_out=file_rule_perf,
                )
            except RuleApplicationError:
                raise
            except Exception as exc:
                logger.warning(
                    "worker_bsg_rules_failed",
                    filepath=filepath,
                    error=str(exc),
                )

        # Cache the extracted entities and relationships if cache is enabled
        if cache_enabled and entities and cache is not None:
            cache.set_ast(
                filepath,
                content_hash,
                entities,
                relationships or [],
                current_mtime,
                size,
                ttl_days,
                variant=cache_variant,
            )

            # Create file snapshot when include_gaps is enabled
            if include_gaps:
                _create_file_snapshot(filepath, content_hash, size, entities, cache)

        # Serialize extraction results using shared helper
        (
            hollow_bytes,
            rel_bytes,
            agent_blob,
            storage_blob,
            global_manifest,
            local_hits,
        ) = _serialize_extraction_result(
            entities,
            relationships or [],
            filepath,
            content_hash,
            zstd_compressor,
        )
        local_hits["rules_loaded"] = (
            len(_WORKER_RULES_CACHE) if _WORKER_RULES_CACHE else 0
        )
        local_hits["rule_perf"] = file_rule_perf

        return WorkerResult(
            filepath,
            content_hash,
            hollow_bytes,
            rel_bytes,
            agent_blob,
            storage_blob,
            global_manifest,
            file_security_audit,
            local_hits,
        )
    except Exception as exc:
        logger.warning(
            "worker_single_pass_parse_failed",
            filepath=filepath,
            error=str(exc),
        )
        return WorkerFailure(filepath, "parse_failed", str(exc))


# ---------------------------------------------------------------------------
# Pipeline orchestration
# ---------------------------------------------------------------------------


def _calculate_optimal_chunk_size(
    sizes: list[int],
    num_workers: int,
) -> int:
    """
    Calculate optimal chunk size based on file sizes for better load balancing.

    Args:
        sizes: List of file sizes in bytes (pre-collected to avoid redundant stat calls)
        num_workers: Number of worker processes
    """
    if not sizes or num_workers <= 0:
        return 50

    mean_size = sum(sizes) / len(sizes)
    if mean_size > 0:
        variance = sum((s - mean_size) ** 2 for s in sizes) / len(sizes)
        std_dev = variance**0.5
        cv = std_dev / mean_size
    else:
        cv = 0

    if cv > 0.5:
        base_chunk = 15
    elif cv > 0.2:
        base_chunk = 35
    else:
        base_chunk = 70

    worker_factor = max(1, num_workers // 4)
    chunk_size = max(5, base_chunk // worker_factor)

    min_chunks = num_workers * 2
    if len(sizes) < min_chunks:
        chunk_size = max(1, len(sizes) // min_chunks)

    return min(chunk_size, 200)


def _wrap_progress_callback(
    progress_callback: Callable[[int], None] | None,
) -> Callable[[int], None] | None:
    """Guard the progress sink: a failing callback must never break extraction."""

    if progress_callback is None:
        return None

    state = {"failed": False}

    def _safe(n: int = 1) -> None:
        if state["failed"]:
            return
        try:
            progress_callback(n)
        except Exception as exc:
            state["failed"] = True
            logger.warning("progress_callback_failed", error=str(exc))

    return _safe


def extract_and_emit_parallel(
    candidates: list[tuple[Path, str]],
    configured_max_file_size_kb: int,
    bsg_cfg: dict[str, Any],
    package_dict: dict | None = None,
    index_id: str | None = None,
    include_gaps: bool = False,
    result_callback: Callable[[WorkerResult], None] | None = None,
    ast_cache_dir: str | None = None,
    progress_callback: Callable[[int], None] | None = None,
    package_map: dict[str, list[dict]] | None = None,
    plugin_host: Any = None,
    preloaded_rules: list[Any] | None = None,
    preloaded_rules_fingerprint: str | None = None,
) -> tuple[list[tuple[str, bytes, bytes, list[dict]]], int, dict[str, Any]]:
    """
    Process files in parallel to parse and emit compressed binary representations
    along with lightweight global manifests of exported definitions.

    ``package_map`` (T3): ``{manifest_dir_rel: [PackageMetadata-dict, …]}`` —
    when present, each file's ``package`` is resolved per file via
    ``_package_for_file`` (nearest ancestor manifest dir, language→manager
    tiebreak). ``package_dict`` remains the legacy single-identity fallback.

    ``progress_callback`` fires exactly once per discovered candidate — success,
    failure, or skip — in the parent process only (workers never touch it). The
    bar total equals ``len(candidates)``, so a parallel→sequential fallback
    re-ticks only files the pool did not already report.
    """
    progress_callback = _wrap_progress_callback(progress_callback)

    # Per-file progress dedupe: a mid-iteration pool failure reprocesses every
    # work item, so completion is keyed on filepath and each candidate ticks at
    # most once across the parallel and fallback loops.
    _reported: set[str] = set()
    # Same dedupe for result_callback: pool-reported files must not be
    # re-streamed to the writer when the fallback reprocesses them.
    _callback_done: set[str] = set()

    def _tick(filepath: str) -> None:
        if progress_callback is not None and filepath not in _reported:
            _reported.add(filepath)
            progress_callback(1)

    bsg_parallel_cfg = bsg_cfg.get("parallel", {})
    parallel_enabled = bsg_parallel_cfg.get("enabled", True)
    max_workers = bsg_parallel_cfg.get("max_workers", 16)

    bsg_cache_cfg = bsg_cfg.get("cache", {})
    cache_enabled = bsg_cache_cfg.get("enabled", True)
    cache_path = bsg_cache_cfg.get("path") or None
    ttl_days = bsg_cache_cfg.get("ttl_days", 30)

    from batho.modules.storage.cache.unified_cache import (
        build_ast_cache_variant as _build_ast_cache_variant,
    )

    identity_fp = ""
    if package_map:
        import hashlib

        identity_fp = hashlib.sha256(
            orjson.dumps(package_map, option=orjson.OPT_SORT_KEYS)
        ).hexdigest()[:12]
    rules_config = bsg_cfg.get("rules", {})
    root_path = bsg_cfg.get("root_path")
    candidates = sorted(
        candidates,
        key=lambda item: (_canonical_relative_path(item[1], root_path), item[1]),
    )

    # Rules dimension of the cache variant: per-file rules stamp metadata
    # onto entities inside workers before set_ast, so a changed rule set
    # must invalidate cached entries or stale (un-enriched) entities return.
    # Load effective rules once in the parent and pass them to workers via
    # initargs — loading per worker repeated the full YAML/plugin scan N
    # times per pool (ARCH-EXTR-018).
    if preloaded_rules is not None:
        preloaded_worker_rules = list(preloaded_rules)
        rules_fingerprint = preloaded_rules_fingerprint or ""
    else:
        preloaded_worker_rules = []
        rules_fingerprint = ""
        if root_path and rules_config:
            try:
                from batho_plugin.rule_engine import load_effective_rules

                preloaded_worker_rules, _rule_load_stats = load_effective_rules(
                    rules_config, Path(root_path), quiet=True
                )
                rules_fingerprint = str(_rule_load_stats.get("rules_fingerprint") or "")
            except Exception as exc:
                logger.warning("bsg_rules_fingerprint_failed", error=str(exc))
                preloaded_worker_rules = []
                rules_fingerprint = ""

    # T15: plugin dimension of the cache variant (spec §9). AST-stage hooks
    # stamp metadata inside the worker before set_ast, so a changed plugin
    # set must invalidate cached entries or hook-derived metadata resurfaces
    # stale. Gated by plugins.fingerprint_in_cache (default true).
    # An empty host (--no-plugins) normalizes to None — same contract as
    # codegraph's self._plugin_host — so identical logical states share one
    # cache variant instead of fragmenting on sha256-of-empty.
    active_plugin_host = (
        plugin_host
        if plugin_host is not None and getattr(plugin_host, "plugin_ids", None)
        else None
    )
    plugin_fingerprint = ""
    if active_plugin_host is not None:
        try:
            from batho.core.config import get_config_for_root

            plugins_cfg = (
                get_config_for_root(root_path).get("plugins", {}) or {}
                if root_path
                else {}
            )
            if plugins_cfg.get("fingerprint_in_cache", True):
                from batho_plugin.fingerprint import fingerprint_from_host

                plugin_fingerprint = fingerprint_from_host(active_plugin_host)
        except Exception as exc:
            logger.warning("plugin_fingerprint_failed", error=str(exc))

    cache_variant = _build_ast_cache_variant(
        include_gaps=include_gaps,
        parsing_config=bsg_cfg.get("parsing", {}),
        identity_fingerprint=identity_fp,
        rules_fingerprint=rules_fingerprint,
        plugin_fingerprint=plugin_fingerprint,
    )

    raw_results = []
    error_count = 0
    pkg_dir_cache: dict[str, dict | None] = {}

    def _pkg_for(filepath: str) -> dict | None:
        if package_map is not None:
            rel = filepath
            if root_path:
                try:
                    rel = Path(filepath).relative_to(root_path).as_posix()
                except ValueError:
                    rel = filepath
            return _package_for_file(rel, package_map, pkg_dir_cache)
        return package_dict

    # Oversize outline mode: files over the configured limit but within the
    # hard outline cap are still indexed (definitions + references) rather
    # than dropped from the graph entirely — a partial view beats a hole.
    # `indexer.oversize_mode`: "skip" (legacy) or "outline" (default).
    from batho.core.config import get_config_for_root as _get_cfg_for_root

    _indexer_cfg = _get_cfg_for_root(root_path).get("indexer", {}) if root_path else {}
    _oversize_mode = str(_indexer_cfg.get("oversize_mode", "outline")).lower()
    _oversize_cap_kb = int(_indexer_cfg.get("oversize_outline_max_kb", 4096))

    def _effective_size_kb(size: int) -> int | None:
        """Per-file read cap: configured limit, or the outline cap for
        oversize-but-bounded files when outline mode is on. None = skip."""
        if size <= configured_max_file_size_kb * 1024:
            return configured_max_file_size_kb
        if _oversize_mode == "outline" and size <= _oversize_cap_kb * 1024:
            return _oversize_cap_kb
        return None

    if not parallel_enabled or len(candidates) == 0:
        logger.info("parallel_disabled_or_empty_candidates")
        # Initialize the global worker variables for the current (main) process
        worker_log_config = (
            dict(_get_cfg_for_root(root_path).get("logging", {})) if root_path else {}
        )
        worker_parsing_config = bsg_cfg.get("parsing", {})
        _initialize_worker(
            worker_log_config,
            cache_path,
            root_path,
            rules_config,
            ast_cache_dir,
            worker_parsing_config,
            active_plugin_host,
            preloaded_worker_rules,
        )

        for file_path, filepath in candidates:
            try:
                stat_info = file_path.stat()
                size = stat_info.st_size
                current_mtime = stat_info.st_mtime
            except OSError:
                error_count += 1
                _tick(filepath)
                continue

            eff_kb = _effective_size_kb(size)
            if eff_kb is None:
                logger.warning(
                    "file_exceeds_max_size_limit",
                    filepath=filepath,
                    size_bytes=size,
                    limit_kb=configured_max_file_size_kb,
                )
                _tick(filepath)
                continue
            if eff_kb != configured_max_file_size_kb:
                logger.info(
                    "oversize_outline_extracted",
                    filepath=filepath,
                    size_bytes=size,
                )

            res = process_file_single_pass_worker(
                file_path,
                filepath,
                current_mtime,
                size,
                cache_enabled,
                cache_path,
                ttl_days,
                eff_kb,
                cache_variant=cache_variant,
                index_id=index_id,
                include_gaps=include_gaps,
                package=_pkg_for(filepath),
                rules_config=rules_config,
                root_path=root_path,
                ast_cache_dir=ast_cache_dir,
            )
            raw_results.append(res)
            if result_callback is not None and isinstance(res, WorkerResult):
                result_callback(res)
                # Heavy blobs are now streamed via callback; trim to save memory
                raw_results[-1] = _trim_result_blobs(res)
            _tick(filepath)
    else:
        cpu_count = os.cpu_count() or 4
        actual_workers = min(cpu_count, max_workers, len(candidates))
        actual_workers = max(1, actual_workers)

        # Cap by available RAM using configured per-worker footprint
        from batho.core.config import get_config_for_root

        memory_cfg = (
            get_config_for_root(root_path).get("memory", {}) if root_path else {}
        )
        max_per_worker_mb = float(memory_cfg.get("max_per_worker_mb", 150.0))
        actual_workers = cap_workers_by_ram(actual_workers, max_per_worker_mb)
        logger.info(
            "bsg_workers_selected",
            workers=actual_workers,
            configured_max=max_workers,
            max_per_worker_mb=max_per_worker_mb,
        )

        # Collect sizes in a single pass to avoid redundant stat calls
        candidate_sizes: list[int] = []
        work_items = []
        for file_path, filepath in candidates:
            try:
                stat_info = file_path.stat()
                size = stat_info.st_size
                current_mtime = stat_info.st_mtime
            except OSError:
                error_count += 1
                _tick(filepath)
                continue
            eff_kb = _effective_size_kb(size)
            if eff_kb is None:
                logger.warning(
                    "file_exceeds_max_size_limit",
                    filepath=filepath,
                    size_bytes=size,
                    limit_kb=configured_max_file_size_kb,
                )
                _tick(filepath)
                continue
            if eff_kb != configured_max_file_size_kb:
                logger.info(
                    "oversize_outline_extracted",
                    filepath=filepath,
                    size_bytes=size,
                )
            candidate_sizes.append(size)
            work_items.append(
                (
                    file_path,
                    filepath,
                    current_mtime,
                    size,
                    cache_enabled,
                    cache_path,
                    ttl_days,
                    eff_kb,
                    cache_variant,
                    index_id,
                    include_gaps,
                    _pkg_for(filepath),
                    rules_config,
                    root_path,
                    ast_cache_dir,
                )
            )

        chunk_size = _calculate_optimal_chunk_size(candidate_sizes, actual_workers)

        logger.info(
            "parallel_single_pass_start",
            workers=actual_workers,
            files=len(work_items),
            chunk_size=chunk_size,
        )

        positions_by_path: dict[str, deque[int]] = defaultdict(deque)
        for idx, item in enumerate(work_items):
            positions_by_path[item[1]].append(idx)
        pending_results: dict[int, WorkerResult | WorkerFailure | None] = {}
        completed_indices: set[int] = set()
        next_emit_index = 0

        def _emit_ready_results() -> None:
            nonlocal next_emit_index
            while next_emit_index in pending_results:
                res = pending_results.pop(next_emit_index)
                item_filepath = work_items[next_emit_index][1]
                raw_results.append(res)
                if result_callback is not None and isinstance(res, WorkerResult):
                    _callback_done.add(item_filepath)
                    result_callback(res)
                    raw_results[-1] = _trim_result_blobs(res)
                next_emit_index += 1

        pool = None
        pool_error: Exception | None = None
        try:
            import multiprocessing as _mp

            from batho.core.config import get_config_for_root

            worker_log_config = (
                dict(get_config_for_root(root_path).get("logging", {}))
                if root_path
                else {}
            )
            worker_parsing_config = bsg_cfg.get("parsing", {})
            ctx = _mp.get_context("spawn")
            pool = ctx.Pool(
                processes=actual_workers,
                initializer=_initialize_worker,
                initargs=(
                    worker_log_config,
                    cache_path,
                    root_path,
                    rules_config,
                    ast_cache_dir,
                    worker_parsing_config,
                    active_plugin_host,
                    preloaded_worker_rules,
                ),
            )
            for filepath, res in pool.imap_unordered(
                _process_file_worker_wrapper, work_items, chunksize=chunk_size
            ):
                positions = positions_by_path.get(filepath)
                if not positions:
                    logger.debug("unexpected_pool_result_filepath", filepath=filepath)
                    raw_results.append(res)
                    if result_callback is not None and isinstance(res, WorkerResult):
                        _callback_done.add(filepath)
                        result_callback(res)
                        raw_results[-1] = _trim_result_blobs(res)
                else:
                    result_index = positions.popleft()
                    completed_indices.add(result_index)
                    pending_results[result_index] = res
                    _emit_ready_results()
                _tick(filepath)
        except Exception as exc:
            pool_error = exc
        finally:
            if pool is not None:
                try:
                    if pool_error is None:
                        close = getattr(pool, "close", None)
                        if callable(close):
                            close()
                    else:
                        terminate = getattr(pool, "terminate", None)
                        if callable(terminate):
                            terminate()
                    join = getattr(pool, "join", None)
                    if callable(join):
                        join()
                except Exception as exc:
                    logger.warning("worker_pool_teardown_failed", error=str(exc))

        if pool_error is not None:
            logger.warning(
                "parallel_extract_and_emit_failed_fallback_sequential",
                error=str(pool_error),
            )
            from batho.core.config import get_config_for_root

            worker_log_config = (
                dict(get_config_for_root(root_path).get("logging", {}))
                if root_path
                else {}
            )
            worker_parsing_config = bsg_cfg.get("parsing", {})
            _initialize_worker(
                worker_log_config,
                cache_path,
                root_path,
                rules_config,
                ast_cache_dir,
                worker_parsing_config,
                active_plugin_host,
                preloaded_worker_rules,
            )

            # Retain completed pool outcomes (emitted or still pending) and
            # process only candidates with no pool outcome. Walking indices in
            # canonical order keeps callback/results ordering deterministic.
            for result_index, item in enumerate(work_items):
                if result_index in pending_results:
                    res = pending_results.pop(result_index)
                    item_filepath = item[1]
                    raw_results.append(res)
                    if result_callback is not None and isinstance(res, WorkerResult):
                        if item_filepath not in _callback_done:
                            _callback_done.add(item_filepath)
                            result_callback(res)
                        raw_results[-1] = _trim_result_blobs(res)
                    continue
                if result_index in completed_indices:
                    continue
                res = process_file_single_pass_worker(*item)
                raw_results.append(res)
                if result_callback is not None and isinstance(res, WorkerResult):
                    if item[1] not in _callback_done:
                        _callback_done.add(item[1])
                        result_callback(res)
                    # Heavy blobs are now streamed via callback; trim to save memory
                    raw_results[-1] = _trim_result_blobs(res)
                _tick(item[1])

    valid_results = []
    merged_audit = {
        "schema_version": "interception-stats.v1",
        "plugins": defaultdict(
            lambda: {"plugin_id": "", "name": "", "interceptions": 0}
        ),
    }

    outcome_counts = {
        "ok": 0,
        "opaque": 0,
        "read_failed": 0,
        "parse_failed": 0,
    }
    for r in raw_results:
        if r is None:
            outcome_counts["parse_failed"] += 1
            error_count += 1
            continue
        if isinstance(r, WorkerFailure):
            outcome_counts[r.status] = outcome_counts.get(r.status, 0) + 1
            if r.status in ("read_failed", "parse_failed"):
                error_count += 1
            continue
        outcome_counts["ok"] += 1
        if not isinstance(r, WorkerResult):
            r = WorkerResult(*r)
        # Merge file security audit fragment
        if r.audit:
            for plugin_id, data in r.audit.get("plugins", {}).items():
                merged_audit["plugins"][plugin_id]["plugin_id"] = plugin_id
                merged_audit["plugins"][plugin_id]["name"] = data.get("name", "")
                merged_audit["plugins"][plugin_id]["interceptions"] += data.get(
                    "interceptions", 0
                )
        local_hits = r.hits or {"rules_applied": 0, "entities_tagged": 0}
        valid_results.append(
            (
                r.filepath,
                r.content_hash,
                r.hollow_bytes,
                r.rel_bytes,
                r.agent_blob,
                r.storage_blob,
                r.global_manifest,
                local_hits,
            )
        )

    valid_results.sort(
        key=lambda item: (_canonical_relative_path(item[0], root_path), item[0])
    )
    merged_audit["plugins"] = dict(merged_audit["plugins"])
    merged_audit["outcome_counts"] = outcome_counts
    merged_audit["opaque_count"] = outcome_counts["opaque"]
    merged_audit["skipped_count"] = outcome_counts["opaque"]
    return valid_results, error_count, merged_audit
