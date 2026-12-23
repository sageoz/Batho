"""batho/modules/graph/builder/resolution/indexes.py — graph-versioned lazy resolution indexes.

Per-graph module/class/hierarchy indexes invalidate through the graph's
monotonic structure/relationship revisions and hold a weak graph reference,
so mutations (including same-size replacements) are visible and object-id
reuse cannot alias unrelated graphs (ARCH-GRAPH-005).
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType, RelationshipType
from batho.modules.graph.builder.resolution.common import (
    _MRO_MAX_DEPTH,
    _PY_IDENTIFIER_RE,
    _RELATIVE_MEMBER_TYPES,
    _TYPE_LIKE_ENTITY_TYPES,
    _member_name_matches,
)
from batho.modules.graph.builder.resolution.context import (
    cache_entry,
    cache_matches,
    graph_revision_key,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class ResolutionIndexesMixin:
    """Lazy per-graph indexes for relative/hierarchy/module-bounded tiers."""

    logger: Any
    _root: Path | None
    _stub_file_norm: dict[str, str]
    _resolution_ctx: Any

    def _norm_rel_path(self, raw_file: str) -> str | None:
        """Repo-relative posix form of an entity file path (memoized).

        Shares the `stub.file` normalization memo — same transformation,
        same cache, one realpath syscall per distinct raw path.
        """
        if not raw_file:
            return None
        cached = self._stub_file_norm.get(raw_file)
        if cached is not None:
            return cached or None
        norm = raw_file
        fp = Path(raw_file)
        if fp.is_absolute() and self._root is not None:
            try:
                norm = fp.resolve().relative_to(self._root).as_posix()
            except (ValueError, OSError):
                norm = fp.as_posix().lstrip("/")
        self._stub_file_norm[raw_file] = norm
        return norm or None

    def _module_entity_map(self, graph: "GraphBackend") -> dict[str, "Entity"]:
        """Normalized repo-relative file path -> MODULE entity, per graph.

        O(#modules) once per graph instance; a module entity is minted for
        every indexed source file (including zero-entity marker files), so
        a hit doubles as the "tracked in this scan" check for candidate
        module files — files outside the scan scope stay pending (T33 F2,
        T34 F2 honest negatives).
        """
        ctx = self._resolution_ctx
        version = graph_revision_key(graph)
        if cache_matches(ctx.lazy_module_map, graph, version):
            return ctx.lazy_module_map[2]
        out: dict[str, Entity] = {}
        for ent in sorted(
            graph.entities_by_type(EntityType.MODULE), key=lambda e: e.id
        ):
            rel = self._norm_rel_path(getattr(ent, "file", "") or "")
            if rel and rel not in out:
                out[rel] = ent
        ctx.lazy_module_map = cache_entry(graph, version, out)
        return out

    def _class_name_index(self, graph: "GraphBackend") -> dict[str, list["Entity"]]:
        """Type-like entity name -> id-sorted entities, per graph.

        Backs the T34 legacy-artifact fallback: when caller_scope is not a
        live entity id (older artifacts carry invocation suffixes), the
        enclosing class is recovered from the id tail plus a directory hint.
        """
        ctx = self._resolution_ctx
        version = graph_revision_key(graph)
        if cache_matches(ctx.lazy_class_index, graph, version):
            return ctx.lazy_class_index[2]
        out: dict[str, list[Entity]] = {}
        for etype in sorted(_TYPE_LIKE_ENTITY_TYPES, key=lambda t: t.name):
            for ent in sorted(graph.entities_by_type(etype), key=lambda e: e.id):
                out.setdefault(ent.name, []).append(ent)
        for entries in out.values():
            entries.sort(key=lambda e: e.id)
        ctx.lazy_class_index = cache_entry(graph, version, out)
        return out

    def _member_in_module(
        self,
        graph: "GraphBackend",
        mod_ent: "Entity",
        member: str,
    ) -> "Entity | None":
        """Entity named `member` (hash-suffix tolerant) in the module's file.

        Same matching convention as the receiver tiers (`_member_name_matches`
        allows the `_[hash]` mangling suffix); deterministic pick — exact
        unmangled name first, then id order.
        """
        matches = [
            ent
            for ent in graph.entities_by_file(getattr(mod_ent, "file", "") or "")
            if ent.type in _RELATIVE_MEMBER_TYPES
            and _member_name_matches(ent.name, member)
        ]
        if not matches:
            return None
        matches.sort(key=lambda e: (e.name != member, e.id))
        return matches[0]

    def _module_has_named_member(
        self,
        graph: "GraphBackend",
        mod_ent: "Entity",
        name: str,
    ) -> bool:
        """Whether ANY entity in the module's file answers to `name` (T34).

        No type filter: if the trailing attribute resolves to anything in
        the module, the bounded tier must not coarsen it — the reference
        stays pending instead (F2 honest negative).
        """
        for ent in graph.entities_by_file(getattr(mod_ent, "file", "") or ""):
            if _member_name_matches(ent.name, name):
                return True
        return False

    _HIERARCHY_CLASS_TYPES: frozenset[EntityType] = frozenset(
        {
            EntityType.CLASS,
            EntityType.INTERFACE,
            EntityType.TRAIT,
            EntityType.STRUCT,
        }
    )
    _HIERARCHY_EVIDENCE_REL_TYPES: frozenset[RelationshipType] = frozenset(
        {
            RelationshipType.IMPORTS,
            RelationshipType.READS,
            RelationshipType.USES,
            RelationshipType.REFERENCES,
            RelationshipType.INHERITS,
            RelationshipType.IMPLEMENTS,
        }
    )

    def _hierarchy_module_keys(self, raw_file: str) -> list[str]:
        rel = self._norm_rel_path(raw_file or "")
        if not rel:
            return []
        parts = list(Path(rel).with_suffix("").parts)
        if parts and parts[-1] in ("__init__", "index", "mod", "lib", "main"):
            # Only strip markers for their own extensions — a Dart/Zig file
            # named main.dart still owns its module name.
            suffix = Path(rel).suffix.lower()
            if parts[-1] == "__init__" or suffix in self._JS_EXTS or suffix == ".rs":
                parts = parts[:-1]
        if not parts:
            return []
        keys = [".".join(parts)]
        if self._root is not None:
            try:
                from batho.modules.extraction.package_roots import (
                    derived_module_variants,
                )

                for dv in derived_module_variants(self._root, parts):
                    key = ".".join(dv)
                    if key and key not in keys:
                        keys.append(key)
            except Exception as exc:
                self.logger.debug(
                    "hierarchy_module_variants_failed",
                    file=raw_file,
                    error=str(exc),
                )
        return keys

    def _hierarchy_index(self, graph: "GraphBackend") -> tuple[
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, str],
    ]:
        """Collision-preserving hierarchy name index for ``graph``.

        No name entry is overwritten: every key maps to the full sorted set
        of candidate entity ids. Qualified keys (module-path + class name)
        let import evidence pick one duplicate class deterministically.
        """
        ctx = self._resolution_ctx
        version = graph_revision_key(graph)
        if cache_matches(ctx.lazy_hierarchy_map, graph, version):
            return ctx.lazy_hierarchy_map[2]
        class_names: dict[str, set[str]] = {}
        qualified: dict[str, set[str]] = {}
        module_names: dict[str, set[str]] = {}
        file_by_id: dict[str, str] = {}
        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if ent.is_contextual_stub:
                continue
            if ent.type in self._HIERARCHY_CLASS_TYPES:
                rel = self._norm_rel_path(getattr(ent, "file", "") or "")
                if rel:
                    file_by_id[ent.id] = rel
                class_names.setdefault(ent.name, set()).add(ent.id)
                if "." in ent.name:
                    tail = ent.name.rsplit(".", 1)[-1]
                    class_names.setdefault(tail, set()).add(ent.id)
                    qualified.setdefault(ent.name, set()).add(ent.id)
                for mod_key in self._hierarchy_module_keys(
                    getattr(ent, "file", "") or ""
                ):
                    qualified.setdefault(f"{mod_key}.{ent.name}", set()).add(ent.id)
                    if "." in ent.name:
                        tail = ent.name.rsplit(".", 1)[-1]
                        qualified.setdefault(f"{mod_key}.{tail}", set()).add(ent.id)
            elif ent.type == EntityType.MODULE:
                if ent.name:
                    module_names.setdefault(ent.name, set()).add(ent.id)
                stem = Path(getattr(ent, "file", "") or "").stem
                if stem:
                    module_names.setdefault(stem, set()).add(ent.id)
        payload = (class_names, qualified, module_names, file_by_id)
        ctx.lazy_hierarchy_map = cache_entry(graph, version, payload)
        return payload

    def _hierarchy_name_map(self, graph: "GraphBackend") -> dict[str, str]:
        """Unique-name -> entity id map (ambiguous names are omitted)."""
        class_names, qualified, module_names, _ = self._hierarchy_index(graph)
        out: dict[str, str] = {}
        for mapping in (class_names, qualified, module_names):
            for name in sorted(mapping):
                ids = mapping[name]
                if len(ids) == 1 and name not in out:
                    out[name] = next(iter(ids))
        return out

    def _hierarchy_evidence(self, graph: "GraphBackend") -> dict[str, set[str]]:
        """Import/reference evidence: entity id -> imported class ids.

        Reads only graph evidence (retargeted/reads relationships and
        contextual stub target names resolved against the qualified index);
        ambiguous edges never vote.
        """
        ctx = self._resolution_ctx
        version = graph_revision_key(graph, include_relationships=True)
        if cache_matches(ctx.lazy_hierarchy_evidence, graph, version):
            return ctx.lazy_hierarchy_evidence[2]
        _class_names, qualified, _module_names, file_by_id = self._hierarchy_index(
            graph
        )
        evidence: dict[str, set[str]] = defaultdict(set)

        def _add_name(src_id: str, target_name: str) -> None:
            norm = self._normalize_ref_token(target_name)
            for cid in qualified.get(norm, ()):
                if cid in file_by_id:
                    evidence[src_id].add(cid)

        for rel in sorted(
            graph.relationships,
            key=lambda r: (r.source_id, r.target_id, str(r.type)),
        ):
            meta = rel.metadata or {}
            if meta.get("ambiguous"):
                continue
            if rel.type not in self._HIERARCHY_EVIDENCE_REL_TYPES:
                continue
            target_ent = graph.get_entity(rel.target_id)
            if target_ent is None:
                continue
            if (
                target_ent.type in self._HIERARCHY_CLASS_TYPES
                and target_ent.id in file_by_id
            ):
                evidence[rel.source_id].add(target_ent.id)
            elif target_ent.is_contextual_stub:
                tname = (target_ent.metadata or {}).get("target_name")
                if tname:
                    _add_name(rel.source_id, str(tname))

        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if not ent.is_contextual_stub:
                continue
            meta = ent.metadata or {}
            if meta.get("ambiguous"):
                continue
            tname = meta.get("target_name")
            caller_scope = meta.get("caller_scope")
            if tname and caller_scope:
                _add_name(str(caller_scope), str(tname))
        ctx.lazy_hierarchy_evidence = cache_entry(graph, version, evidence)
        return evidence

    def _hierarchy_candidate_ids(
        self,
        ref: str,
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
    ) -> tuple[list[str], bool]:
        class_names, qualified, _module_names, _file_by_id = index
        normalized = self._normalize_ref_token(ref)
        if not normalized:
            return [], False
        if "." in normalized:
            exact = qualified.get(normalized)
            if exact:
                return sorted(exact), True
            tail = normalized.rsplit(".", 1)[-1]
            return sorted(class_names.get(tail, ())), False
        return sorted(class_names.get(normalized, ())), False

    def _resolve_hierarchy_ref(
        self,
        graph: "GraphBackend",
        entity: "Entity",
        ref: str,
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
    ) -> str | None:
        """Resolve one base/extends/implements ref with evidence, or None.

        Order: exact qualified match, import evidence visible in the
        referencing class, same-file (same-module) class, then explicit
        ambiguity (None) — never an arbitrary duplicate-name winner.
        """
        candidates, exact_qualified = self._hierarchy_candidate_ids(ref, index)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        if exact_qualified:
            ev_ids = sorted(set(candidates) & evidence.get(entity.id, set()))
            if len(ev_ids) == 1:
                return ev_ids[0]
            return None
        ev_ids = sorted(set(candidates) & evidence.get(entity.id, set()))
        if len(ev_ids) == 1:
            return ev_ids[0]
        if len(ev_ids) > 1:
            return None
        file_by_id = index[3]
        ent_file = file_by_id.get(entity.id)
        if ent_file:
            same_file = [cid for cid in candidates if file_by_id.get(cid) == ent_file]
            if len(same_file) == 1:
                return same_file[0]
        return None

    def _class_base_ids(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
    ) -> list[str]:
        metadata = dict(class_ent.metadata or {})
        refs: list[str] = []
        for raw in (metadata.get("bases"), metadata.get("extends")):
            refs.extend(self._extract_type_references(raw))
        ordered: list[str] = []
        seen: set[str] = set()
        for ref in refs:
            target_id = self._resolve_hierarchy_ref(
                graph, class_ent, ref, index, evidence
            )
            if target_id and target_id != class_ent.id and target_id not in seen:
                seen.add(target_id)
                ordered.append(target_id)
        return ordered

    def _mro_linearization(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
        cache: dict[str, list[str]],
        stack: set[str],
    ) -> list[str]:
        cached = cache.get(class_ent.id)
        if cached is not None:
            return cached
        if class_ent.id in stack or len(stack) >= _MRO_MAX_DEPTH:
            return [class_ent.id]
        next_stack = set(stack)
        next_stack.add(class_ent.id)
        bases = self._class_base_ids(graph, class_ent, index, evidence)
        seqs: list[list[str]] = []
        for base_id in bases:
            base_ent = graph.get_entity(base_id)
            if base_ent is None or base_ent.type not in _TYPE_LIKE_ENTITY_TYPES:
                continue
            seqs.append(
                self._mro_linearization(
                    graph, base_ent, index, evidence, cache, next_stack
                )
            )
        if not seqs:
            cache[class_ent.id] = [class_ent.id]
            return cache[class_ent.id]
        seqs.append(list(bases))
        order = [class_ent.id]
        pending = [list(seq) for seq in seqs]
        while any(pending):
            nonempty = [seq for seq in pending if seq]
            candidate = None
            for seq in nonempty:
                head = seq[0]
                if all(head not in other[1:] for other in nonempty):
                    candidate = head
                    break
            if candidate is None:
                # Inconsistent/cyclic hierarchy: degrade to left-to-right
                # declared order (never entity-id order).
                for seq in nonempty:
                    for cid in seq:
                        if cid not in order:
                            order.append(cid)
                break
            if candidate not in order:
                order.append(candidate)
            for seq in pending:
                if seq and seq[0] == candidate:
                    seq.pop(0)
        cache[class_ent.id] = order
        return order

    def _mro_member_lookup(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        member: str,
    ) -> "Entity | None":
        """First base-class member along the C3-ish declared-base MRO.

        Base refs resolve through the same collision-preserving, evidence-
        aware hierarchy index as relation derivation. Declared base order is
        preserved (A before B), never sorted by entity id. Cycles are
        guarded and depth is capped — honest pending, never a hang.
        """
        index = self._hierarchy_index(graph)
        evidence = self._hierarchy_evidence(graph)
        order = self._mro_linearization(graph, class_ent, index, evidence, {}, set())
        for class_id in order[1:]:
            base_ent = graph.get_entity(class_id)
            if base_ent is None or base_ent.type not in _TYPE_LIKE_ENTITY_TYPES:
                continue
            match = self._find_member_callable(
                graph, base_ent.file, f"{base_ent.name}.{member}"
            )
            if match is not None:
                return match
        return None
