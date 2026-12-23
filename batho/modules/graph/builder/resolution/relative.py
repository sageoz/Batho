"""batho/modules/graph/builder/resolution/relative.py — Python relative and module-bounded tiers.

Implements Python dotted-relative imports (T33), enclosing-class self-member
lookup (T34), and module-bounded attribute reads (T34).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.package_roots import relative_import_candidates
from batho.modules.extraction.scope_manager import ScopeManager, SymbolInfo
from batho.modules.graph.builder.resolution.common import (
    _BOUNDED_REL_TYPES,
    _PY_IDENTIFIER_RE,
    _PY_RELATIVE_IMPORT_RE,
    _TYPE_LIKE_ENTITY_TYPES,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class PythonRelativeResolutionMixin:
    """Python relative-import, enclosing-class, and module-bounded tiers."""

    logger: Any
    _root: Path | None
    _stub_strategy_meta: dict[str, dict[str, Any]]

    def _resolve_python_relative_import(
        self,
        graph: "GraphBackend",
        target_name: str,
        stub_file: str,
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T33: Python dotted-relative import resolution.

        `from .writer import read_ipc_table` captures target_name
        '.writer.read_ipc_table'; the leading-dot count addresses the
        importer's package chain (PEP 328), the package-roots machinery
        bounds ascents at the top-level package, and the module/member split
        tries the longest module prefix that is a tracked file. The member
        must name an entity in the resolved module — an absent member stays
        pending (T34's module-bounded tier is a separate, explicit decision
        and is deliberately not smuggled in here).

        Returns `(SymbolInfo, 'relative_path')` or None.
        """
        if lang_hint != "python" or not stub_file or self._root is None:
            return None
        if _PY_RELATIVE_IMPORT_RE.fullmatch(target_name) is None:
            return None
        dots = len(target_name) - len(target_name.lstrip("."))
        rest_parts = target_name[dots:].split(".")
        importer_parts = stub_file.split("/")
        mod_map = self._module_entity_map(graph)
        for i in range(len(rest_parts), 0, -1):
            mod_parts = rest_parts[:i]
            member_parts = rest_parts[i:]
            # `from mod import name` — the member is always one identifier;
            # longer tails cannot be an import shape and must not be guessed.
            if len(member_parts) > 1:
                continue
            candidates = relative_import_candidates(
                self._root,
                importer_parts,
                dots,
                mod_parts,
            )
            if candidates is None:
                # Package-context failure is shape-independent — no split
                # can rescue it (ascent escapes the package, or the importer
                # has no package at all).
                return None
            mod_ent = None
            for cand_parts in candidates:
                cand_base = "/".join(cand_parts)
                for ext in (".py", ".pyi"):
                    mod_ent = mod_map.get(cand_base + ext)
                    if mod_ent is not None:
                        break
                if mod_ent is not None:
                    break
            if mod_ent is None:
                continue
            if not member_parts:
                # The whole dotted remainder is a module (`from . import b`,
                # `from .. import models`) — resolve the module entity.
                return (
                    SymbolInfo(
                        symbol_id=mod_ent.id,
                        symbol_type=mod_ent.type.name,
                        scope_path=mod_ent.file,
                        is_external=False,
                    ),
                    "relative_path",
                )
            match = self._member_in_module(graph, mod_ent, member_parts[0])
            if match is None:
                continue  # member absent — try the next (shorter) module split
            return (
                SymbolInfo(
                    symbol_id=match.id,
                    symbol_type=match.type.name,
                    scope_path=match.file,
                    is_external=False,
                ),
                "relative_path",
            )
        return None

    def _enclosing_class_entity(
        self,
        stub: "Entity",
        graph: "GraphBackend",
    ) -> "Entity | None":
        """The class entity enclosing the stub's caller, or None.

        Primary: the caller entity's parent chain (a method entity's parent
        is its class; the walk stops at the first type-like entity).
        Fallback for legacy artifacts whose caller_scope is not a live
        entity id: parse the class name out of the id tail and locate the
        class entity through the per-graph name index, directory-hinted by
        the scope path. Ambiguous matches stay unresolved — no resolution.
        """
        caller_scope = stub.metadata.get("caller_scope") or ""
        if not caller_scope:
            return None
        caller_ent = graph.get_entity(caller_scope)
        entity = caller_ent
        seen: set[str] = set()
        while entity is not None and entity.id not in seen:
            seen.add(entity.id)
            if entity.type in _TYPE_LIKE_ENTITY_TYPES:
                return entity
            parent_id = getattr(entity, "parent_id", None)
            entity = graph.get_entity(parent_id) if parent_id else None
        if caller_ent is not None:
            return None  # live caller entity but no type-like ancestor
        # Legacy caller_scope (`.../<Class>#<method>_[hash]().@76`): the
        # class name is the tail segment before the first '#'; the scope
        # path (everything after the 4 id-space fields) provides the
        # directory hint.
        tail = caller_scope.rsplit("/", 1)[-1].split("#", 1)[0]
        if not _PY_IDENTIFIER_RE.fullmatch(tail):
            return None
        scope_path = caller_scope
        if caller_scope.count(" ") >= 4:
            scope_path = caller_scope.split(" ", 4)[4]
        scope_path = scope_path.split("#", 1)[0].split("(", 1)[0]
        dir_hint = scope_path.rsplit("/", 1)[0] if "/" in scope_path else ""
        matches = []
        for ent in self._class_name_index(graph).get(tail, ()):
            ent_rel = self._norm_rel_path(getattr(ent, "file", "") or "") or ""
            if (
                not dir_hint
                or ent_rel == dir_hint
                or ent_rel.startswith(dir_hint + "/")
            ):
                matches.append(ent)
        # Ambiguous fallback matches stay unresolved (no id/name winner).
        return matches[0] if len(matches) == 1 else None

    def _resolve_enclosing_class_method(
        self,
        stub: "Entity",
        graph: "GraphBackend",
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T34: intra-class `self.<name>` resolution.

        receiver_var == 'self' and the reference is a direct call/attr of
        shape `self.<name>` (single dot — chains like `self.logger.warning`
        stay pending; the deep-receiver guard owns those). The member is
        looked up on the enclosing class's own file, then along the class's
        INHERITS chain (MRO) when the graph carries base-class edges.

        Returns `(SymbolInfo, 'enclosing_class_method')` or None.
        """
        if lang_hint != "python":
            return None
        target_name = stub.metadata.get("target_name") or ""
        if not target_name.startswith("self.") or target_name.count(".") != 1:
            return None
        member = target_name[len("self.") :]
        if not _PY_IDENTIFIER_RE.fullmatch(member):
            return None
        class_ent = self._enclosing_class_entity(stub, graph)
        if class_ent is None:
            return None
        match = self._find_member_callable(
            graph,
            class_ent.file,
            f"{class_ent.name}.{member}",
        )
        if match is None:
            match = self._mro_member_lookup(graph, class_ent, member)
        if match is None:
            return None
        return (
            SymbolInfo(
                symbol_id=match.id,
                symbol_type=match.type.name,
                scope_path=match.file,
                is_external=False,
            ),
            "enclosing_class_method",
        )

    def _module_entity_for_dotted(
        self,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        mod_map: dict[str, "Entity"],
        dotted: str,
    ) -> "Entity | None":
        """The MODULE entity for a first-party dotted module path, or None.

        Registered dotted module paths resolve through the symbol table;
        single-segment roots (`batho` from `batho/__init__.py`) never
        register (len(parts) > 1 guard) and fall back to the module-entity
        map by file path. Nothing is minted — an unresolvable prefix means
        the reference stays pending.
        """
        info = scope_manager.resolve_symbol_strict(dotted)
        if info is not None and not getattr(info, "is_external", False):
            ent = graph.get_entity(info.symbol_id)
            if ent is not None and ent.type == EntityType.MODULE:
                return ent
        rel_base = dotted.replace(".", "/")
        for cand in (rel_base + ".py", rel_base + ".pyi", rel_base + "/__init__.py"):
            ent = mod_map.get(cand)
            if ent is not None:
                return ent
        return None

    def _submodule_entity(
        self,
        mod_map: dict[str, "Entity"],
        cur_mod: "Entity",
        segment: str,
    ) -> "Entity | None":
        """The MODULE entity for `segment` as a submodule of cur_mod's file."""
        cur_rel = self._norm_rel_path(getattr(cur_mod, "file", "") or "")
        if not cur_rel or "/" not in cur_rel:
            return None
        base_dir = cur_rel.rsplit("/", 1)[0]
        for cand in (
            f"{base_dir}/{segment}.py",
            f"{base_dir}/{segment}.pyi",
            f"{base_dir}/{segment}/__init__.py",
        ):
            ent = mod_map.get(cand)
            if ent is not None:
                return ent
        return None

    def _resolve_module_attribute_bounded(
        self,
        stub: "Entity",
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T34: module-bounded resolution of module-constant attribute reads.

        A pending `reads`/`imports` stub whose dotted target chain walks to
        a first-party module and whose trailing attribute has no entity in
        that module resolves to the module entity itself — a file-granularity
        dependency at 0.70, never a symbol-level fabrication. Absolute
        chains only (`batho.mcp.errors.CLIENT_ERROR`); relative-import
        chains are T33's tier and keep their own stricter contract. Chains
        deeper than one attribute walk module-by-module as far as the
        filesystem structure allows; a failed intermediate hop leaves the
        whole reference pending (no partial fabrication).

        Returns `(SymbolInfo, 'module_attribute_bounded')` or None; on
        success the trailing attribute is stashed in
        `self._stub_strategy_meta[stub.id]['bounded_attribute']` for the
        caller to merge into persisted metadata.
        """
        if lang_hint != "python":
            return None
        reference_type = (stub.metadata.get("reference_type") or "").lower()
        if reference_type:
            if reference_type not in ("reads", "imports"):
                return None
        else:
            # Hollow in-memory graphs drop reference_type from stub metadata
            # (pipeline hollow topology preserves only caller_scope/
            # target_name/receiver_var) — recover it from the incoming
            # edge's type. No incoming reads/imports edge → not a
            # module-attribute read; the reference stays pending.
            rel_types = {
                rel.type
                for rel in graph.get_rels_by_endpoint(stub.id)
                if rel.target_id == stub.id
            }
            if not (rel_types & _BOUNDED_REL_TYPES):
                return None
        target_name = stub.metadata.get("target_name") or ""
        if not target_name or target_name.startswith(".") or "." not in target_name:
            return None
        parts = target_name.split(".")
        if not all(_PY_IDENTIFIER_RE.fullmatch(p) for p in parts):
            return None
        mod_map = self._module_entity_map(graph)
        cur_mod: Entity | None = None
        tail: list[str] = []
        for k in range(len(parts) - 1, 0, -1):
            mod_ent = self._module_entity_for_dotted(
                graph,
                scope_manager,
                mod_map,
                ".".join(parts[:k]),
            )
            if mod_ent is None:
                continue
            candidate: Entity | None = mod_ent
            candidate_tail = parts[k:]
            for segment in candidate_tail[:-1]:
                nxt = self._submodule_entity(mod_map, candidate, segment)
                if nxt is None:
                    candidate = None
                    break
                candidate = nxt
            if candidate is None:
                continue
            attr = candidate_tail[-1]
            if self._module_has_named_member(graph, candidate, attr):
                # The attribute exists as an entity — bounded would coarsen
                # a real member; the reference stays pending instead.
                return None
            cur_mod = candidate
            tail = candidate_tail
            break
        if cur_mod is None:
            return None
        if tail:
            self._stub_strategy_meta[stub.id] = {
                "bounded_attribute": ".".join(tail),
            }
        return (
            SymbolInfo(
                symbol_id=cur_mod.id,
                symbol_type=cur_mod.type.name,
                scope_path=cur_mod.file,
                is_external=False,
            ),
            "module_attribute_bounded",
        )
