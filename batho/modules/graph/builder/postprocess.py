"""batho/modules/graph/builder/postprocess.py — graph consistency, pruning, and derivation passes.

Owns cycle detection, orphan pruning, hierarchy/override/rationale-doc edge
derivation, and consistency validation. Uses the public parser registry
mapping (no private extraction import) for code-extension classification.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph.builder.build_context import resolve_runtime_config
from batho.modules.graph.builder.resolution.common import (
    DOC_LINK_MAX_BYTES,
    DOC_LINK_MAX_TARGETS,
)
from batho.modules.graph.builder.updater import validate_graph_consistency

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class PostProcessMixin:
    """Post-materialization graph passes (pruning, cycles, derivations)."""

    logger: Any
    _root: Path | None
    _keep_nodes: set[str]
    _HIERARCHY_CLASS_TYPES: frozenset[EntityType]

    def _cycle_key(self, cycle: list[str]) -> tuple[str, ...]:
        if not cycle:
            return ()
        base = cycle[:-1] if len(cycle) > 1 and cycle[0] == cycle[-1] else list(cycle)
        if not base:
            return ()
        rotations = [tuple(base[i:] + base[:i]) for i in range(len(base))]
        return min(rotations)

    def _format_cycle_path(self, graph: "GraphBackend", cycle: list[str]) -> str:
        labels: list[str] = []
        for node_id in cycle:
            entity = graph.get_entity(node_id)
            labels.append(entity.name if entity is not None else node_id)
        return " -> ".join(labels)

    def find_cycles(
        self, graph: "GraphBackend", relationship_type: RelationshipType
    ) -> list[list[str]]:
        adjacency: dict[str, list[str]] = defaultdict(list)
        for rel in graph.relationships:
            if rel.type == relationship_type:
                if (
                    rel.source_id == rel.target_id
                    and relationship_type == RelationshipType.IMPORTS
                ):
                    continue  # skip self-loops for imports (recursion, not a cycle)
                adjacency[rel.source_id].append(rel.target_id)

        visited: set[str] = set()
        seen_keys: set[tuple[str, ...]] = set()
        cycles: list[list[str]] = []
        for node in adjacency:
            adjacency[node].sort()

        for start_node in sorted(adjacency):
            if start_node in visited:
                continue

            path_index: dict[str, int] = {}
            path_list: list[str] = []

            # stack holds tuples of (node, neighbor_index)
            stack = [(start_node, 0)]
            visited.add(start_node)
            path_index[start_node] = 0
            path_list.append(start_node)

            while stack:
                node, edge_idx = stack[-1]
                neighbors = adjacency.get(node, [])

                if edge_idx < len(neighbors):
                    neighbor = neighbors[edge_idx]
                    stack[-1] = (node, edge_idx + 1)

                    if neighbor in path_index:
                        # Cycle detected!
                        start_index = path_index[neighbor]
                        cycle = path_list[start_index:] + [neighbor]
                        key = self._cycle_key(cycle)
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            cycles.append(cycle)
                    elif neighbor not in visited:
                        visited.add(neighbor)
                        path_index[neighbor] = len(path_list)
                        path_list.append(neighbor)
                        stack.append((neighbor, 0))
                else:
                    stack.pop()
                    path_index.pop(node)
                    path_list.pop()

        return cycles

    def _collect_consistency_issues(
        self, graph: "GraphBackend"
    ) -> tuple[list[str], dict[str, int], bool, bool]:
        cfg = resolve_runtime_config(getattr(self, "_root", None))
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        cycle_cfg = (
            graph_cfg.get("cycle_detection", {}) if isinstance(graph_cfg, dict) else {}
        )
        cycle_enabled = bool(cycle_cfg.get("enabled", True))
        cycle_fatal = bool(cycle_cfg.get("fatal", False))

        issues: list[str] = []
        cycle_counts = {"imports": 0, "inherits": 0}

        broken_relationships = not validate_graph_consistency(graph)
        if broken_relationships:
            issues.append("Broken relationships detected in graph")

        if cycle_enabled:
            import_cycles = self.find_cycles(graph, RelationshipType.IMPORTS)
            inherit_cycles = self.find_cycles(graph, RelationshipType.INHERITS)
            cycle_counts["imports"] = len(import_cycles)
            cycle_counts["inherits"] = len(inherit_cycles)

            log_fn = self.logger.error if cycle_fatal else self.logger.warning
            for cycle in import_cycles:
                issues.append(
                    f"Cyclic import detected: {self._format_cycle_path(graph, cycle)}"
                )
                log_fn(
                    "cyclic_import_detected",
                    cycle=self._format_cycle_path(graph, cycle),
                )
            for cycle in inherit_cycles:
                issues.append(
                    f"Cyclic inheritance detected: {self._format_cycle_path(graph, cycle)}"
                )
                log_fn(
                    "cyclic_inheritance_detected",
                    cycle=self._format_cycle_path(graph, cycle),
                )

        return issues, cycle_counts, broken_relationships, cycle_fatal

    def validate_graph_consistency(self, graph: "GraphBackend") -> list[str]:
        """Validate graph consistency and return a list of issues."""
        issues, _, _, _ = self._collect_consistency_issues(graph)
        return issues

    def _is_exported_entity(self, entity: Entity) -> bool:
        meta = dict(entity.metadata or {})
        if meta.get("is_exported"):
            return True
        if meta.get("exported"):
            return True
        return False

    def is_orphan(
        self,
        graph: "GraphBackend",
        node_id: str,
        *,
        keep_exports: bool | None = None,
        keep_entry_points: bool | None = None,
    ) -> bool:
        if node_id in self._keep_nodes:
            return False

        entity = graph.get_entity(node_id)
        if entity is None:
            return False

        cfg = resolve_runtime_config(getattr(self, "_root", None))
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        orphan_cfg = (
            graph_cfg.get("orphan_pruning", {}) if isinstance(graph_cfg, dict) else {}
        )
        keep_entry = (
            keep_entry_points
            if keep_entry_points is not None
            else bool(orphan_cfg.get("keep_entry_points", True))
        )
        keep_exports_flag = (
            keep_exports
            if keep_exports is not None
            else bool(orphan_cfg.get("keep_exports", True))
        )

        if keep_entry and entity.type == EntityType.ENTRY_POINT:
            return False
        if keep_exports_flag and self._is_exported_entity(entity):
            return False

        return not (
            graph.has_incoming_edges(node_id) or graph.has_outgoing_edges(node_id)
        )

    def prune_orphan_nodes(
        self,
        graph: "GraphBackend",
        *,
        keep_exports: bool | None = None,
        keep_entry_points: bool | None = None,
    ) -> int:
        cfg = resolve_runtime_config(getattr(self, "_root", None))
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        orphan_cfg = (
            graph_cfg.get("orphan_pruning", {}) if isinstance(graph_cfg, dict) else {}
        )
        if not bool(orphan_cfg.get("enabled", True)):
            return 0

        keep_entry = (
            keep_entry_points
            if keep_entry_points is not None
            else bool(orphan_cfg.get("keep_entry_points", True))
        )
        keep_exports_flag = (
            keep_exports
            if keep_exports is not None
            else bool(orphan_cfg.get("keep_exports", True))
        )

        # 1. O(E) pass to collect all connected entity IDs
        active_node_ids = set()
        for rel in graph.relationships:
            active_node_ids.add(rel.source_id)
            active_node_ids.add(rel.target_id)

        # 2. O(V) pass to identify orphans using C-optimized set logic
        all_entity_ids = set(graph.entities.keys())
        orphan_ids = all_entity_ids - active_node_ids

        orphans = []
        for node_id in sorted(orphan_ids):
            if node_id in self._keep_nodes:
                continue
            entity = graph.get_entity(node_id)
            if entity is None:
                continue
            if keep_entry and entity.type == EntityType.ENTRY_POINT:
                continue
            # EXTERNAL_SYMBOL entities are reference targets (stdlib/third-party)
            # that may not have incoming edges yet; keep them so dependency
            # resolution benchmarks can find them in the artifact.
            # T13: contextual stubs are EXTERNAL_SYMBOL too — resolved stubs
            # lose their edge (retargeted) and must still be pruned as orphans.
            if (
                entity.type == EntityType.EXTERNAL_SYMBOL
                and not entity.is_contextual_stub
            ):
                continue
            if keep_exports_flag and self._is_exported_entity(entity):
                continue
            orphans.append(node_id)

        for node_id in orphans:
            # remove_node handles all index cleanup (orphans have no rels by
            # construction, so this is equivalent to the previous inline pops).
            graph.remove_node(node_id)

        if orphans:
            self.logger.info(
                "orphan_nodes_pruned",
                pruned=len(orphans),
            )

        return len(orphans)

    @staticmethod
    def _normalize_ref_token(text: str) -> str:
        normalized = text.strip().strip(",;")
        normalized = re.sub(r"\s+as\s+\w+$", "", normalized).strip()
        if (
            len(normalized) >= 2
            and normalized[0] == normalized[-1]
            and normalized[0] in {'"', "'", "`"}
        ):
            normalized = normalized[1:-1].strip()
        elif normalized.startswith("<") and normalized.endswith(">"):
            normalized = normalized[1:-1].strip()
        return normalized.replace("::", ".").strip()

    @classmethod
    def _lookup_candidates(cls, ref_text: str) -> list[str]:
        base = cls._normalize_ref_token(ref_text)
        if not base:
            return []

        ordered: list[str] = []
        seen: set[str] = set()

        def _add(value: str) -> None:
            token = cls._normalize_ref_token(value)
            if not token or token in seen:
                return
            seen.add(token)
            ordered.append(token)

        _add(base)

        if "/" in base:
            tail = base.rsplit("/", 1)[-1]
            _add(tail)
            if "." in tail:
                _add(tail.rsplit(".", 1)[0])

        if "." in base:
            _add(base.rsplit(".", 1)[-1])

        if ":" in base and not base.startswith(("http://", "https://")):
            _add(base.rsplit(":", 1)[-1])

        return ordered

    @staticmethod
    def _extract_type_references(raw: Any) -> list[str]:
        reserved = {
            "class",
            "extends",
            "implements",
            "interface",
            "public",
            "private",
            "protected",
            "internal",
            "abstract",
            "final",
            "static",
            "trait",
            "struct",
        }

        values: list[str] = []
        if isinstance(raw, list):
            values = [str(item) for item in raw if str(item).strip()]
        elif isinstance(raw, str):
            values = [raw]
        elif raw is not None:
            values = [str(raw)]

        refs: list[str] = []
        seen: set[str] = set()
        for value in values:
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_\.]*", value):
                lowered = token.lower()
                if lowered in reserved:
                    continue
                if token in seen:
                    continue
                seen.add(token)
                refs.append(token)
        return refs

    def _derive_hierarchy_relations(self, graph: "GraphBackend") -> int:
        """Derive INHERITS/IMPLEMENTS edges from entity metadata."""
        if not graph.entities:
            return 0

        index = self._hierarchy_index(graph)
        evidence = self._hierarchy_evidence(graph)
        class_entities = [
            ent
            for ent in sorted(graph.entities.values(), key=lambda e: e.id)
            if ent.type in self._HIERARCHY_CLASS_TYPES
        ]

        existing = {
            (
                rel.source_id,
                rel.target_id,
                rel.type,
            )
            for rel in graph.relationships
        }

        added = 0
        for entity in class_entities:
            metadata = dict(entity.metadata or {})
            # e5b7c9d1 fix: `bases` refs (C# base_list) mix base classes and
            # interfaces — classify by the resolved target's entity type.
            relation_specs = [
                ("bases", metadata.get("bases")),
                (RelationshipType.INHERITS, metadata.get("extends")),
                (RelationshipType.IMPLEMENTS, metadata.get("implements")),
            ]
            for relation_type, raw_refs in relation_specs:
                for ref in self._extract_type_references(raw_refs):
                    target_id = self._resolve_hierarchy_ref(
                        graph, entity, ref, index, evidence
                    )
                    if not target_id or target_id == entity.id:
                        continue

                    if relation_type == "bases":
                        target_ent = graph.get_entity(target_id)
                        if (
                            target_ent is not None
                            and target_ent.type == EntityType.INTERFACE
                        ):
                            resolved_type = RelationshipType.IMPLEMENTS
                        else:
                            resolved_type = RelationshipType.INHERITS
                    else:
                        resolved_type = relation_type

                    key = (entity.id, target_id, resolved_type)
                    if key in existing:
                        continue

                    existing.add(key)
                    graph.add_relationship(
                        Relationship(
                            source_id=entity.id,
                            target_id=target_id,
                            type=resolved_type,
                            metadata={"derived": True, "reason": "metadata_hierarchy"},
                        )
                    )
                    added += 1

        return added

    def _doc_text(self, doc: Entity) -> str:
        """Read a DOCUMENT entity's source text from disk (graph entities are
        hollow — raw_content is not materialized at this stage)."""
        path = Path(str(getattr(doc, "file", "") or ""))
        candidates = [path]
        if self._root is not None and not path.is_absolute():
            candidates.append(self._root / path)
        for cand in candidates:
            try:
                if cand.is_file() and cand.stat().st_size <= DOC_LINK_MAX_BYTES:
                    return cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        return ""

    def _derive_rationale_doc_links(self, graph: "GraphBackend") -> int:
        """T5: DOCUMENT → MODULE RATIONALE_FOR edges from path mentions.

        A doc token links to a module only when the token's path segments form
        an exact *unique* suffix of the module's path segments — never a bare
        substring (common segments like `core`/`utils`/`services` must not
        fabricate edges on large repos), and ambiguous suffixes are skipped
        entirely. Cap: 5 edges per document, emitted in deterministic order.

        Build-time-only derivation: this pass sees only the in-build graph.
        On the patch path that graph holds the changed-file batch, so a
        changed doc that mentions an *unchanged* module emits no edge here —
        full `batho build` re-derives over the complete entity set.
        """
        docs = [
            e
            for e in sorted(graph.entities.values(), key=lambda ent: ent.id)
            if e.type == EntityType.DOCUMENT
            and (
                (e.metadata or {}).get("language") == "markdown"
                or str(getattr(e, "file", "")).lower().endswith((".md", ".markdown"))
            )
        ]
        mod_segments: list[tuple[str, list[str]]] = []
        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if ent.type == EntityType.MODULE:
                parts = [
                    p
                    for p in str((ent.metadata or {}).get("module_path") or "").split(
                        "."
                    )
                    if p
                ]
                if parts:
                    mod_segments.append((ent.id, parts))
        if not docs or not mod_segments:
            return 0

        from batho.modules.extraction.submodules.parser_factory.registry import (
            REGISTRY,
        )

        code_exts = {ext.lstrip(".").lower() for ext in REGISTRY}
        token_pat = re.compile(r"[A-Za-z0-9_@\-]+(?:[./\\][A-Za-z0-9_@\-]+)+")
        # FIX: suffix-map the module segments once — {suffix tuple -> module
        # ids} (same shape as build_module_suffix_index in package_roots.py).
        # Token matching is then one dict lookup per token instead of an
        # O(modules) scan with a `mparts[-k:]` slice per compare.
        suffix_map: dict[tuple[str, ...], list[str]] = {}
        for mid, mparts in mod_segments:
            for i in range(len(mparts)):
                suffix_map.setdefault(tuple(mparts[i:]), []).append(mid)
        added = 0
        for doc in sorted(docs, key=lambda e: e.id):
            text = self._doc_text(doc)
            if not text:
                continue
            # Per-doc dedupe via the endpoint index — O(degree) instead of an
            # O(R) tuple set materialized over every relationship in the
            # graph just to dedupe ≤5 edges per doc.
            existing = {
                (rel.source_id, rel.target_id, rel.type)
                for rel in graph.get_rels_by_endpoint(doc.id)
            }
            targets: set[str] = set()
            for token in token_pat.findall(text):
                segs = [s for s in re.split(r"[./\\]", token) if s]
                if segs and segs[-1].lower() in code_exts:
                    segs = segs[:-1]
                if len(segs) < 2:
                    continue
                hits = suffix_map.get(tuple(segs), ())
                if len(set(hits)) == 1:
                    targets.add(hits[0])
            for target_id in sorted(targets)[:DOC_LINK_MAX_TARGETS]:
                key = (doc.id, target_id, RelationshipType.RATIONALE_FOR)
                if key in existing:
                    continue
                existing.add(key)
                graph.add_relationship(
                    Relationship(
                        source_id=doc.id,
                        target_id=target_id,
                        type=RelationshipType.RATIONALE_FOR,
                        metadata={
                            "derived": True,
                            "reason": "doc_module_mention",
                            "edge_class": "annotation",
                            "semantic": True,
                        },
                        confidence=0.75,
                    )
                )
                added += 1
        return added

    def _derive_override_edges(self, graph: "GraphBackend") -> int:
        """Derive OVERRIDES edges from CONTAINS + INHERITS relationships.

        Build-time-only derivation (same scope as _derive_rationale_doc_links):
        on the patch path the graph holds only the changed-file batch, so an
        override whose base/parent lives in an unchanged file emits no edge —
        full `batho build` re-derives over the complete entity set.
        """
        if not graph.entities:
            return 0

        class_methods: dict[str, dict[str, list[str]]] = defaultdict(
            lambda: defaultdict(list)
        )
        parent_map: dict[str, set[str]] = defaultdict(set)
        # FIX 6: accumulate existing, class_methods and parent_map in a single
        # pass over relationships instead of two (one for existing, one for the
        # CONTAINS/INHERITS scan). New OVERRIDES edges are added in a separate
        # subsequent loop so existing is fully populated before deduplication.
        existing: set[tuple[str, str, RelationshipType]] = set()

        for rel in graph.relationships:
            existing.add((rel.source_id, rel.target_id, rel.type))
            if rel.type == RelationshipType.CONTAINS:
                parent = graph.get_entity(rel.source_id)
                child = graph.get_entity(rel.target_id)
                if parent is None or child is None:
                    continue
                if parent.type != EntityType.CLASS or child.type != EntityType.METHOD:
                    continue
                class_methods[parent.id][child.name].append(child.id)
            elif rel.type == RelationshipType.INHERITS:
                source = graph.get_entity(rel.source_id)
                target = graph.get_entity(rel.target_id)
                if source is None or target is None:
                    continue
                if source.type != EntityType.CLASS or target.type != EntityType.CLASS:
                    continue
                parent_map[source.id].add(target.id)

        added = 0
        for class_id in sorted(class_methods):
            methods_by_name = class_methods[class_id]
            if not methods_by_name:
                continue

            stack = sorted(parent_map.get(class_id, set()))
            visited: set[str] = set()
            ancestors: list[str] = []
            while stack:
                ancestor_id = stack.pop()
                if ancestor_id in visited:
                    continue
                visited.add(ancestor_id)
                ancestors.append(ancestor_id)
                stack.extend(sorted(parent_map.get(ancestor_id, set())))

            for ancestor_id in sorted(ancestors):
                ancestor_methods = class_methods.get(ancestor_id, {})
                if not ancestor_methods:
                    continue

                for method_name in sorted(methods_by_name):
                    child_method_ids = methods_by_name[method_name]
                    parent_method_ids = ancestor_methods.get(method_name, [])
                    if not parent_method_ids:
                        continue

                    for child_method_id in sorted(child_method_ids):
                        for parent_method_id in sorted(parent_method_ids):
                            if child_method_id == parent_method_id:
                                continue
                            key = (
                                child_method_id,
                                parent_method_id,
                                RelationshipType.OVERRIDES,
                            )
                            if key in existing:
                                continue

                            existing.add(key)
                            graph.add_relationship(
                                Relationship(
                                    source_id=child_method_id,
                                    target_id=parent_method_id,
                                    type=RelationshipType.OVERRIDES,
                                    metadata={
                                        "derived": True,
                                        "reason": "method_name_and_inheritance",
                                    },
                                )
                            )
                            added += 1

        return added
