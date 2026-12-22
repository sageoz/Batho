"""batho/modules/extraction/scope_manager.py — Hierarchical scope and symbol resolution store."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from batho.core.config import ConfigRootNotSetError, get_active_root
from batho.modules.extraction.package_roots import derived_module_variants
from batho.utils.logging import get_logger

logger = get_logger(__name__, component="scope_manager")

# Pre-compiled regex for removing parameter hash suffixes from symbol names
_PARAM_HASH_PATTERN = re.compile(r"_\[[a-fA-F0-9]+\]")

# Languages sharing one stdlib/dep surface — a namespaced lookup for one
# falls back to its sibling before the flat key (npm covers both JS and TS;
# the JVM family compiles jointly — G1).
_LANG_SIBLINGS: dict[str, tuple[str, ...]] = {
    "javascript": ("typescript",),
    "typescript": ("javascript",),
    "java": ("kotlin", "scala"),
    "kotlin": ("java", "scala"),
    "scala": ("java", "kotlin"),
}


def _namespaced_keys(name: str, lang_hint: str) -> list[str]:
    """Namespaced lookup candidates for ``name`` under ``lang_hint``.

    Yields ``"{lang}:{name}"`` then sibling-language variants. The flat
    ``name`` fallback is handled by the caller.
    """
    keys = [f"{lang_hint}:{name}"]
    for sibling in _LANG_SIBLINGS.get(lang_hint, ()):
        keys.append(f"{sibling}:{name}")
    return keys


@dataclass(frozen=True, slots=True)
class SymbolInfo:
    """Information about a symbol in scope."""

    symbol_id: str
    symbol_type: str  # class, function, variable, etc.
    scope_path: str
    is_external: bool = False
    is_heuristic: bool = False
    is_ambiguous: bool = False
    ambiguous_candidates: tuple[str, ...] = ()


class ReadWriteLock:
    """
    A fair reader-writer lock that prevents starvation.
    Multiple readers can hold the lock simultaneously, but only one writer.
    Uses a FIFO queue to ensure fairness and prevent writer starvation.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._readers_ok = threading.Condition(self._lock)
        self._writers_ok = threading.Condition(self._lock)
        self._readers = 0
        self._writers = 0
        self._waiting_readers = 0
        self._waiting_writers = 0
        self._write_turn = False  # True if writers have priority

    def acquire_read(self) -> None:
        with self._lock:
            self._waiting_readers += 1
            # Wait if there are active writers or if it's write turn and there are waiting writers
            while self._writers > 0 or (self._write_turn and self._waiting_writers > 0):
                self._readers_ok.wait()
            self._waiting_readers -= 1
            self._readers += 1

    def release_read(self) -> None:
        with self._lock:
            self._readers -= 1
            if self._readers == 0:
                # Give writers a turn if any are waiting
                if self._waiting_writers > 0:
                    self._write_turn = True
                self._writers_ok.notify_all()
                self._readers_ok.notify_all()

    def acquire_write(self) -> None:
        with self._lock:
            self._waiting_writers += 1
            # Wait for all readers to finish and current writer to release
            while self._readers > 0 or self._writers > 0:
                self._writers_ok.wait()
            self._waiting_writers -= 1
            self._writers = 1

    def release_write(self) -> None:
        with self._lock:
            self._writers = 0
            # Give readers a turn if any are waiting
            if self._waiting_readers > 0:
                self._write_turn = False
            self._readers_ok.notify_all()
            self._writers_ok.notify_all()

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        self.acquire_read()
        try:
            yield
        finally:
            self.release_read()

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        self.acquire_write()
        try:
            yield
        finally:
            self.release_write()


class ScopeManager:
    """
    Manages hierarchical scopes for symbol resolution.

    Supports nested scopes (module -> class -> function) and
    cross-file symbol resolution via a global symbol table.
    """

    def __init__(self, root: Path | str | None = None) -> None:
        self._root: Path | None = Path(root).resolve() if root is not None else None
        self._local_data = threading.local()

        # Partitioned locks and data stores
        self._global_lock = threading.RLock()
        self._locks: dict[str, ReadWriteLock] = {}

        # Maps partition_key -> (name -> SymbolInfo). Values are unique
        # symbols or deterministic ambiguity sentinels; all colliding
        # candidates live in the parallel *_candidates maps below.
        self._partitioned_global: dict[str, dict[str, SymbolInfo]] = {}
        self._partitioned_local: dict[str, dict[str, dict[str, SymbolInfo]]] = {}
        self._global_candidates: dict[str, dict[str, dict[str, SymbolInfo]]] = {}
        self._local_candidates: dict[
            str, dict[str, dict[str, dict[str, SymbolInfo]]]
        ] = {}

        # Sentinel cache for failed lookups (Eclipse JDT TheNotFoundType pattern).
        # Avoids repeated O(n) lookups for names known to be unresolvable.
        # Must be cleared via clear_failed_lookups() after registering new symbols.
        self._failed_lookups: set[str] = set()
        self._failed_lock = threading.Lock()

        # Lazily-built module-suffix index (T11 package-alias resolution).
        # Populated by the graph builder; every symbol-table mutation must
        # invalidate it via _invalidate_resolution_indexes().
        self._batho_module_suffix_index = None

        # Stdlib flat-key precedence: a third-party flat registration must
        # never overwrite (or pre-empt) a stdlib flat key — e.g. `black`
        # re-exports `Enum`, and without this guard `enum.Enum` resolves to
        # black's copy. Stdlib registrations always win.
        self._stdlib_flat_keys: set[str] = set()
        self._stdlib_lock = threading.Lock()

    @property
    def _scope_stack(self) -> list[str]:
        if not hasattr(self._local_data, "stack"):
            self._local_data.stack = []
        return self._local_data.stack

    def _get_partition_key(self, name: str) -> str:
        """Partition symbol tables by package/namespace prefix to reduce lock contention."""
        # E.g. hierarchical ID prefix: 'batho pip my_app' -> partition 'my_app'
        if name.startswith("batho "):
            parts = name.split()
            if len(parts) >= 3:
                return parts[2]

        # Fallback: first component of dot-path or slash-path
        clean_name = name.replace("/", ".").replace("#", ".").replace("().", "")
        parts = clean_name.split(".")
        return parts[0] if parts else "default"

    def _get_partition_lock(self, partition: str) -> ReadWriteLock:
        with self._global_lock:
            if partition not in self._locks:
                self._locks[partition] = ReadWriteLock()
                self._partitioned_global[partition] = {}
                self._partitioned_local[partition] = {}
                self._global_candidates[partition] = {}
                self._local_candidates[partition] = {}
            return self._locks[partition]

    @staticmethod
    def _candidate_view(candidates: dict[str, SymbolInfo]) -> SymbolInfo:
        """Effective SymbolInfo view, or a deterministic ambiguity sentinel.

        Project (non-external) candidates outrank same-named externals, and
        verified export hits outrank heuristic synthesis — matching
        ``resolve_symbol_candidates`` precedence.
        """
        values = list(candidates.values())
        project = [c for c in values if not c.is_external]
        if project:
            pool = project
        else:
            verified = [c for c in values if not c.is_heuristic]
            pool = verified or values
        if len(pool) == 1:
            return pool[0]
        ids = tuple(sorted(c.symbol_id for c in pool))
        first = min(pool, key=lambda c: (c.symbol_id, c.symbol_type))
        return SymbolInfo(
            symbol_id="",
            symbol_type="ambiguous",
            scope_path=first.scope_path,
            is_external=all(c.is_external for c in pool),
            is_ambiguous=True,
            ambiguous_candidates=ids,
        )

    def push_scope(self, scope_name: str, scope_type: str) -> str:
        """Enter a new scope and return its full path."""
        # scope_stack is thread-local, no locks needed to manipulate the stack itself
        stack = self._scope_stack
        if stack:
            parent = stack[-1]
            scope_path = f"{parent}/{scope_name}"
        else:
            scope_path = scope_name

        stack.append(scope_path)

        # Initialize local scope map for the new path
        partition = self._get_partition_key(scope_path)
        lock = self._get_partition_lock(partition)
        with lock.write_lock():
            self._partitioned_local[partition].setdefault(scope_path, {})

        return scope_path

    def pop_scope(self) -> str | None:
        """Exit current scope and return its path."""
        stack = self._scope_stack
        if not stack:
            return None
        return stack.pop()

    def get_current_scope(self) -> str:
        """Get current scope path, or empty string if no scope."""
        stack = self._scope_stack
        return stack[-1] if stack else ""

    def _invalidate_resolution_indexes(self) -> None:
        """Clear lazily-built resolution indexes after a symbol-table
        mutation. Only the module-suffix index today — the failed-lookup
        sentinel cache is NOT cleared here (it would defeat the cache)."""
        self._batho_module_suffix_index = None

    def define_symbol(
        self, name: str, symbol_id: str, symbol_type: str, is_global: bool = False
    ) -> bool:
        """Define a symbol in the current scope or the global table.

        Returns True when the symbol table changed (new candidate), False
        when the identical candidate was already registered.
        """
        if symbol_id.startswith("unresolved:"):
            # Contract guard: a contextual stub is a reference-site record,
            # never a resolution target. Registering one lets exact_match
            # resolve stubs to stubs (or to themselves).
            logger.warning(
                "stub_symbol_registration_rejected",
                name=name,
                symbol_id=symbol_id,
            )
            return False
        # Module-suffix index contract: the lazily-built index maps dotted
        # suffixes of FIRST-PARTY MODULE symbols only (build_module_suffix_index
        # filters is_external and symbol_type != "MODULE"). Non-module defines
        # cannot change it — invalidating on every define defeated the cache
        # and forced a full global-table rescan per stub during resolution.
        if symbol_type == "MODULE":
            self._invalidate_resolution_indexes()
        current_scope = self.get_current_scope()
        symbol_info = SymbolInfo(
            symbol_id=symbol_id,
            symbol_type=symbol_type,
            scope_path=current_scope,
            is_external=False,
        )

        clean_name = _PARAM_HASH_PATTERN.sub("", name)

        if is_global or not current_scope:
            changed = self._store_global_candidate(name, symbol_info)
            if clean_name != name:
                changed = (
                    self._store_global_candidate(clean_name, symbol_info) or changed
                )
            return changed
        partition = self._get_partition_key(current_scope)
        lock = self._get_partition_lock(partition)
        changed = False
        with lock.write_lock():
            scope_cands = self._local_candidates[partition].setdefault(
                current_scope, {}
            )
            for _name in (name, clean_name):
                cands = scope_cands.setdefault(_name, {})
                prior = cands.get(symbol_info.symbol_id)
                if prior is None or prior != symbol_info:
                    cands[symbol_info.symbol_id] = symbol_info
                    changed = True
                self._partitioned_local[partition].setdefault(current_scope, {})[
                    _name
                ] = self._candidate_view(cands)
        return changed

    def _store_global_candidate(self, name: str, symbol_info: SymbolInfo) -> bool:
        partition = self._get_partition_key(name)
        lock = self._get_partition_lock(partition)
        changed = False
        with lock.write_lock():
            cands = self._global_candidates[partition].setdefault(name, {})
            prior = cands.get(symbol_info.symbol_id)
            if prior is None or prior != symbol_info:
                cands[symbol_info.symbol_id] = symbol_info
                changed = True
            self._partitioned_global[partition][name] = self._candidate_view(cands)
        return changed

    def _qualified_name_pairs(self, filepath: str) -> list[tuple[str, str]]:
        """Return ``(module_dot, module_slash)`` prefixes for ``filepath``.

        Evidence-derived alternate import-path spellings for the file are
        included, matching the FQN variants registered by
        :meth:`define_global_symbol_qualified`.
        """
        root: Path | None = self._root
        if root is None:
            try:
                root = get_active_root()
            except ConfigRootNotSetError:
                root = None
        module_parts: list[str] = []
        fp = Path(filepath)
        if root:
            try:
                candidate = fp if fp.is_absolute() else root / fp
                rel_path = candidate.relative_to(root)
                module_parts = list(rel_path.with_suffix("").parts)
            except ValueError as exc:
                logger.debug(
                    "scope_module_path_resolution_failed",
                    filepath=filepath,
                    root=str(root),
                    error=str(exc),
                )
        if not module_parts and not fp.is_absolute():
            # filepath is already repo-relative; its parts ARE the module path.
            # Degenerate paths ('', '.') have no name — with_suffix raises
            # "PosixPath('.') has an empty name" for them; external-scope
            # rows ride on the '.' pseudo-file, so this must not crash.
            try:
                module_parts = list(fp.with_suffix("").parts)
            except ValueError as exc:
                logger.debug(
                    "scope_relative_path_parse_failed",
                    filepath=filepath,
                    error=str(exc),
                )
        if not module_parts:
            stem = fp.stem if fp.name else ""
            if stem and stem != "__init__":
                module_parts = [stem]
            elif fp.parent.name:
                module_parts = [fp.parent.name]

        if module_parts and module_parts[-1] == "__init__":
            module_parts.pop()

        module_parts = [part for part in module_parts if part]
        if not module_parts:
            return []
        variants = [module_parts]
        # Register every evidence-derived import-path spelling too —
        # stub FQNs use import paths, not file paths. Package-marker
        # chains, manifest-declared roots, and configured roots are
        # computed per file; nothing is guessed by directory name.
        for dv in derived_module_variants(root, module_parts):
            if dv and dv != module_parts:
                variants.append(dv)
        return [(".".join(parts), "/".join(parts)) for parts in variants]

    def define_global_symbol_qualified(
        self,
        name: str,
        symbol_id: str,
        symbol_type: str,
        filepath: str,
        is_global: bool = False,
    ) -> None:
        """
        Define a symbol in the scope manager under its local name,
        as well as its qualified names relative to the package root.
        """
        # Always define the unqualified name
        self.define_symbol(name, symbol_id, symbol_type, is_global=is_global)

        # Calculate qualified names relative to the package root
        if is_global:
            for module_dot, module_slash in self._qualified_name_pairs(filepath):
                # Define qualified variants
                self.define_symbol(
                    f"{module_dot}.{name}", symbol_id, symbol_type, is_global=is_global
                )
                self.define_symbol(
                    f"{module_slash}/{name}",
                    symbol_id,
                    symbol_type,
                    is_global=is_global,
                )

    def define_global_symbols_qualified_bulk(
        self,
        entries: list[tuple[str, str, str, str]],
    ) -> None:
        """Bulk equivalent of ``define_global_symbol_qualified(..., is_global=True)``.

        Amortizes partition-lock acquisition and per-file module-variant
        computation across a whole project symbol table (cold build and
        patch project-scope load). Final candidate maps and ambiguity views
        match sequential definition; names/partitions retain encounter
        order and each key's effective view is recomputed once.
        """
        if not entries:
            return
        current_scope = self.get_current_scope()
        variant_pairs_cache: dict[str, list[tuple[str, str]]] = {}
        updates: dict[str, dict[str, list[tuple[str, SymbolInfo]]]] = {}
        invalidates_module_index = False
        for name, symbol_id, symbol_type, filepath in entries:
            if symbol_id.startswith("unresolved:"):
                logger.warning(
                    "stub_symbol_registration_rejected",
                    name=name,
                    symbol_id=symbol_id,
                )
                continue
            if symbol_type == "MODULE":
                invalidates_module_index = True
            symbol_info = SymbolInfo(
                symbol_id=symbol_id,
                symbol_type=symbol_type,
                scope_path=current_scope,
                is_external=False,
            )
            clean_name = _PARAM_HASH_PATTERN.sub("", name)
            keys = [name]
            if clean_name != name:
                keys.append(clean_name)
            pairs = variant_pairs_cache.get(filepath)
            if pairs is None:
                pairs = self._qualified_name_pairs(filepath)
                variant_pairs_cache[filepath] = pairs
            for module_dot, module_slash in pairs:
                keys.append(f"{module_dot}.{name}")
                keys.append(f"{module_slash}/{name}")
                if clean_name != name:
                    keys.append(f"{module_dot}.{clean_name}")
                    keys.append(f"{module_slash}/{clean_name}")
            for key in keys:
                partition = self._get_partition_key(key)
                part_updates = updates.setdefault(partition, {})
                part_updates.setdefault(key, []).append((symbol_id, symbol_info))

        for partition, part_updates in updates.items():
            lock = self._get_partition_lock(partition)
            with lock.write_lock():
                cand_map = self._global_candidates[partition]
                part_global = self._partitioned_global[partition]
                for key, key_updates in part_updates.items():
                    cands = cand_map.setdefault(key, {})
                    for sid, info in key_updates:
                        prior = cands.get(sid)
                        if prior is None or prior != info:
                            cands[sid] = info
                    part_global[key] = self._candidate_view(cands)
        if invalidates_module_index:
            self._invalidate_resolution_indexes()

    def add_external_symbol(
        self,
        name: str,
        symbol_id: str,
        symbol_type: str,
        *,
        stdlib: bool = False,
        is_heuristic: bool = False,
    ) -> None:
        """Add an external symbol (from another package) to global table.

        ``stdlib=True`` marks the registration as language-stdlib: it always
        lands (overwriting any earlier same-name flat hit) and claims the
        flat key so later third-party registrations of the same bare name
        (common for re-exports) are rejected instead of shadowing the
        stdlib symbol.

        No index invalidation here: externals are excluded from the
        module-suffix index by construction (build_module_suffix_index filters
        ``is_external``), and dotpath synthesis registers synthesized externals
        per resolved stub — invalidating on each would rebuild the index once
        per stub (the module-suffix rebuild storm).
        """
        if not stdlib:
            with self._stdlib_lock:
                if name in self._stdlib_flat_keys:
                    logger.debug(
                        "external_shadow_rejected",
                        name=name,
                        symbol_id=symbol_id,
                    )
                    return
        else:
            with self._stdlib_lock:
                self._stdlib_flat_keys.add(name)
        symbol_info = SymbolInfo(
            symbol_id=symbol_id,
            symbol_type=symbol_type,
            scope_path="external",
            is_external=True,
            is_heuristic=is_heuristic,
        )

        partition = self._get_partition_key(name)
        lock = self._get_partition_lock(partition)

        with lock.write_lock():
            cands = self._global_candidates[partition].setdefault(name, {})
            if stdlib:
                # Stdlib registrations claim the flat key outright (preserves
                # the historical stdlib-precedence contract).
                cands.clear()
            else:
                # External export tables are single-winner (DependencyIndexer
                # resolves key collisions deterministically and re-registers
                # the winner); a later external registration replaces prior
                # external candidates while project (non-external) candidates
                # stay intact and outrank externals at resolution time.
                for existing_id in [
                    sid
                    for sid, cand in cands.items()
                    if cand.is_external and sid != symbol_id
                ]:
                    del cands[existing_id]
            cands[symbol_id] = symbol_info
            self._partitioned_global[partition][name] = self._candidate_view(cands)

    def iter_global_symbols(self, prefix: str = "") -> Iterator[tuple[str, SymbolInfo]]:
        """Iterate registered global symbols whose name starts with prefix.

        Used for package re-export aliasing (``from .mod import *`` in
        __init__.py) which must enumerate a submodule's public names.
        Deterministic sorted order; ambiguity sentinels are skipped because
        they are not a concrete symbol to copy.

        Each partition is snapshotted before yielding: callers register
        aliases mid-iteration (``define_symbol`` inside the loop), and a
        live ``dict.items()`` view raises ``RuntimeError`` on mutation.
        """
        with self._global_lock:
            partitions = sorted(self._partitioned_global)
        for part in partitions:
            with self._global_lock:
                items = sorted(self._partitioned_global.get(part, {}).items())
            for name, info in items:
                if getattr(info, "is_ambiguous", False):
                    continue
                if not prefix or name.startswith(prefix):
                    yield name, info

    def _local_symbol_candidates(self, scope: str, name: str) -> list[SymbolInfo]:
        partition = self._get_partition_key(scope)
        lock = self._get_partition_lock(partition)
        with lock.read_lock():
            cands = (
                self._local_candidates.get(partition, {}).get(scope, {}).get(name, {})
            )
            return sorted(cands.values(), key=lambda i: (i.symbol_id, i.symbol_type))

    def _global_symbol_candidates(self, name: str) -> list[SymbolInfo]:
        partition = self._get_partition_key(name)
        lock = self._get_partition_lock(partition)
        with lock.read_lock():
            cands = self._global_candidates.get(partition, {}).get(name, {})
            return sorted(cands.values(), key=lambda i: (i.symbol_id, i.symbol_type))

    def resolve_symbol_candidates(
        self, name: str, lang_hint: str | None = None
    ) -> list[SymbolInfo]:
        """Return every concrete candidate for ``name`` in deterministic order.

        Collisions are preserved (never last-write-wins): project (non-
        external) candidates outrank externals; external candidates prefer
        verified export-table hits over heuristic prefix synthesis.
        """
        # 1. Local scopes (innermost first).
        for scope in reversed(self._scope_stack):
            local = self._local_symbol_candidates(scope, name)
            if local:
                return local

        # 2. Flat global lookup — project symbols win over same-named
        #    externals; multiple project definitions stay ambiguous.
        flat = self._global_symbol_candidates(name)
        project = [c for c in flat if not c.is_external]
        if project:
            return project

        # 3. Namespaced external keys (per-language external fallback).
        if lang_hint:
            for ns_name in _namespaced_keys(name, lang_hint):
                ns = self._global_symbol_candidates(ns_name)
                if ns:
                    verified = [c for c in ns if not c.is_heuristic]
                    return verified or ns

        if flat:
            verified = [c for c in flat if not c.is_heuristic]
            return verified or flat
        return []

    def resolve_symbol(
        self, name: str, lang_hint: str | None = None
    ) -> SymbolInfo | None:
        """
        Resolve symbol by searching from the current scope stack outward,
        then check the exact global partition matching the name.

        Duplicate definitions produce an explicit ambiguity sentinel with
        ``is_ambiguous=True`` and sorted ``ambiguous_candidates`` — never an
        insertion-order winner.

        With ``lang_hint`` (the importing file's language), namespaced
        external keys (``"{lang}:{name}"`` — including the JS/TS sibling
        language) outrank an external flat hit, but project-defined flat
        symbols always win over same-named externals (e.g. a project-local
        ``json`` module beats the stdlib stub).
        """
        candidates = self.resolve_symbol_candidates(name, lang_hint)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        ids = tuple(sorted(c.symbol_id for c in candidates))
        return SymbolInfo(
            symbol_id="",
            symbol_type="ambiguous",
            scope_path=candidates[0].scope_path,
            is_external=all(c.is_external for c in candidates),
            is_ambiguous=True,
            ambiguous_candidates=ids,
        )

    def _resolve_global(self, name: str) -> SymbolInfo | None:
        """Exact global-partition lookup for ``name`` (ambiguity-aware)."""
        candidates = self._global_symbol_candidates(name)
        if not candidates:
            return None
        return self._candidate_view({c.symbol_id: c for c in candidates})

    def resolve_symbol_strict(
        self, name: str, lang_hint: str | None = None
    ) -> SymbolInfo | None:
        """
        Resolve symbol with exact match only, with sentinel caching.

        Uses a failed-lookup cache (Eclipse JDT's TheNotFoundType pattern) to
        avoid repeated O(n) lookups for names known to be unresolvable.
        Call clear_failed_lookups() after registering new symbols so that
        previously-failed lookups are retried.
        """
        # Namespaced and flat lookups can disagree — key the sentinel by the
        # hinted form so a namespaced miss doesn't poison the flat lookup.
        cache_key = f"{lang_hint}:{name}" if lang_hint else name

        # Fast path: check failed-lookup cache
        with self._failed_lock:
            if cache_key in self._failed_lookups:
                return None

        result = self.resolve_symbol(name, lang_hint)

        # Cache failures
        if result is None:
            with self._failed_lock:
                self._failed_lookups.add(cache_key)

        return result

    def clear_failed_lookups(self) -> None:
        """Clear the failed-lookup sentinel cache.

        Call this after registering new symbols (e.g., after
        _register_project_symbols or _materialize_external_symbols) so
        previously-failed lookups are retried against the new symbols.
        """
        with self._failed_lock:
            self._failed_lookups.clear()
        self._invalidate_resolution_indexes()

    def resolve_symbol_dotpath(
        self, name: str, lang_hint: str | None = None
    ) -> SymbolInfo | None:
        """
        Resolve a dotted symbol by progressively checking:
        1. Exact match (existing resolve_symbol)
        2. Module prefix match: "json.dumps" → check if "json" is external,
           then synthesize SymbolInfo for "json.dumps"
        """
        # 1. Exact match
        info = self.resolve_symbol(name, lang_hint)
        if info:
            if getattr(info, "is_ambiguous", False):
                return None
            return info

        # 2. Module prefix match (for external symbols)
        if "." in name:
            parts = name.split(".")
            for i in range(len(parts) - 1, 0, -1):
                prefix = ".".join(parts[:i])
                prefix_info = self.resolve_symbol(prefix, lang_hint)
                if (
                    prefix_info
                    and not getattr(prefix_info, "is_ambiguous", False)
                    and prefix_info.is_external
                ):
                    # Synthesize SymbolInfo for the sub-symbol. The parent
                    # being external is an assumption, not a verified export
                    # hit — mark heuristic so downstream confidence and
                    # endpoint materialization keep provenance distinct
                    # (ARCH-GRAPH-001).
                    # Separator guard (f6ae6dea546c): a prefix synthesized for
                    # an intermediate module (e.g. `pyarrow/compute`) carries
                    # no trailing delimiter — without the guard the member
                    # append corrupts to `pyarrow/computeequal` depending on
                    # registration order.
                    sep = "" if prefix_info.symbol_id.endswith(("/", ".")) else "."
                    return SymbolInfo(
                        symbol_id=f"{prefix_info.symbol_id}{sep}{'.'.join(parts[i:])}",
                        symbol_type="external",
                        scope_path=prefix_info.scope_path,
                        is_external=True,
                        is_heuristic=True,
                    )

        # 2b. Slash-subpath prefix match — npm `@scope/pkg/sub`, go `pkg/sub`,
        # cargo module paths. Import specifiers address package *roots* plus a
        # subpath, but dep introspection only registers the root module.
        # `@scope` alone is never a package — scoped names need ≥2 segments.
        if "/" in name:
            parts = name.split("/")
            min_prefix = 2 if name.startswith("@") else 1
            for i in range(len(parts) - 1, min_prefix - 1, -1):
                prefix = "/".join(parts[:i])
                prefix_info = self.resolve_symbol(prefix, lang_hint)
                if (
                    prefix_info
                    and not getattr(prefix_info, "is_ambiguous", False)
                    and prefix_info.is_external
                ):
                    # Same separator guard as the dotpath branch
                    # (f6ae6dea546c): `pkg/sub` + `x` must not become
                    # `pkg/subx` when the intermediate prefix was synthesized.
                    sep = "" if prefix_info.symbol_id.endswith("/") else "/"
                    return SymbolInfo(
                        symbol_id=f"{prefix_info.symbol_id}{sep}{'/'.join(parts[i:])}",
                        symbol_type="external",
                        scope_path=prefix_info.scope_path,
                        is_external=True,
                        is_heuristic=True,
                    )

        # 2c. Hyphen/underscore first-segment variant — cargo manifests declare
        # `tauri-plugin-shell` while Rust code writes `use tauri_plugin_shell`.
        first, _sep, rest = name.partition(".")
        if "_" in first or "-" in first:
            for variant in (first.replace("_", "-"), first.replace("-", "_")):
                if variant == first:
                    continue
                variant_info = self.resolve_symbol(variant, lang_hint)
                if (
                    variant_info
                    and not getattr(variant_info, "is_ambiguous", False)
                    and variant_info.is_external
                ):
                    return SymbolInfo(
                        symbol_id=(
                            f"{variant_info.symbol_id}{rest}"
                            if rest
                            else variant_info.symbol_id
                        ),
                        symbol_type="external",
                        scope_path=variant_info.scope_path,
                        is_external=True,
                        is_heuristic=True,
                    )

        return None

    @property
    def global_symbol_count(self) -> int:
        """Return the number of unique global symbols across all partitions.

        Counts distinct ``symbol_id``s: externals register under both a flat
        and a ``"{lang}:{name}"`` key sharing one id, and project symbols
        under FQN variants — a raw key count would report ~2x for externals.

        Note: Under concurrent access, this count is an approximation
        as partition locks are acquired sequentially, not atomically.
        """
        with self._global_lock:
            partitions = list(self._partitioned_global.keys())
        seen: set[str] = set()
        for part in partitions:
            lock = self._get_partition_lock(part)
            with lock.read_lock():
                cand_map = self._global_candidates.get(part, {})
                if cand_map:
                    for cands in cand_map.values():
                        for sid in cands:
                            if sid:
                                seen.add(sid)
                else:
                    for info in self._partitioned_global[part].values():
                        if info.symbol_id:
                            seen.add(info.symbol_id)
        return len(seen)

    def get_global_symbols(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Serialize global symbol partitions."""
        with self._global_lock:
            partitions = list(self._partitioned_global.keys())

        serialized = {}
        for part in partitions:
            lock = self._get_partition_lock(part)
            with lock.read_lock():
                serialized[part] = {
                    name: {
                        "symbol_id": info.symbol_id,
                        "symbol_type": info.symbol_type,
                        "scope_path": info.scope_path,
                        "is_external": info.is_external,
                        "is_heuristic": info.is_heuristic,
                        "is_ambiguous": info.is_ambiguous,
                        "ambiguous_candidates": list(info.ambiguous_candidates),
                    }
                    for name, info in self._partitioned_global[part].items()
                }
        return serialized

    def load_global_symbols(self, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        """Load global symbol partitions from serialized data."""
        with self._global_lock:
            for part, symbols_map in data.items():
                lock = self._get_partition_lock(part)
                with lock.write_lock():
                    loaded: dict[str, SymbolInfo] = {}
                    loaded_cands: dict[str, dict[str, SymbolInfo]] = {}
                    for name, info in symbols_map.items():
                        sym_info = SymbolInfo(
                            symbol_id=info["symbol_id"],
                            symbol_type=info["symbol_type"],
                            scope_path=info["scope_path"],
                            is_external=info.get("is_external", False),
                            is_heuristic=info.get("is_heuristic", False),
                            is_ambiguous=info.get("is_ambiguous", False),
                            ambiguous_candidates=tuple(
                                info.get("ambiguous_candidates", ())
                            ),
                        )
                        loaded[name] = sym_info
                        if sym_info.is_ambiguous:
                            loaded_cands[name] = {
                                sid: SymbolInfo(
                                    symbol_id=sid,
                                    symbol_type="ambiguous",
                                    scope_path=sym_info.scope_path,
                                    is_external=sym_info.is_external,
                                )
                                for sid in sym_info.ambiguous_candidates
                            }
                        else:
                            loaded_cands[name] = {sym_info.symbol_id: sym_info}
                    self._partitioned_global[part] = loaded
                    self._global_candidates[part] = loaded_cands
        self._invalidate_resolution_indexes()

    def merge_global_symbols_from(self, source: "ScopeManager") -> None:
        """Merge global partitions from ``source`` without serialize/reload.

        Equivalent to ``load_global_symbols(source.get_global_symbols())``:
        source partitions replace target partitions wholesale, ambiguity
        sentinels reconstruct candidate maps identically, and resolution
        indexes are invalidated once.
        """
        if source is self:
            return
        with source._global_lock:
            partitions = list(source._partitioned_global.keys())
        for part in partitions:
            src_lock = source._get_partition_lock(part)
            with src_lock.read_lock():
                src_global = dict(source._partitioned_global.get(part, {}))
            dst_lock = self._get_partition_lock(part)
            with dst_lock.write_lock():
                loaded: dict[str, SymbolInfo] = {}
                loaded_cands: dict[str, dict[str, SymbolInfo]] = {}
                for name, info in src_global.items():
                    if info.is_ambiguous:
                        loaded[name] = SymbolInfo(
                            symbol_id=info.symbol_id,
                            symbol_type=info.symbol_type,
                            scope_path=info.scope_path,
                            is_external=info.is_external,
                            is_heuristic=info.is_heuristic,
                            is_ambiguous=True,
                            ambiguous_candidates=tuple(info.ambiguous_candidates),
                        )
                        loaded_cands[name] = {
                            sid: SymbolInfo(
                                symbol_id=sid,
                                symbol_type="ambiguous",
                                scope_path=info.scope_path,
                                is_external=info.is_external,
                            )
                            for sid in info.ambiguous_candidates
                        }
                    else:
                        sym_info = SymbolInfo(
                            symbol_id=info.symbol_id,
                            symbol_type=info.symbol_type,
                            scope_path=info.scope_path,
                            is_external=info.is_external,
                            is_heuristic=info.is_heuristic,
                            is_ambiguous=False,
                            ambiguous_candidates=(),
                        )
                        loaded[name] = sym_info
                        loaded_cands[name] = {sym_info.symbol_id: sym_info}
                self._partitioned_global[part] = loaded
                self._global_candidates[part] = loaded_cands
        self._invalidate_resolution_indexes()
