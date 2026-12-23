"""batho_plugin/semantic_edges.py — semantic and annotation-edge derivation.

Derives semantic relationships between tagged entities (API/auth/db/env/infra
tags) and materializes tag-driven annotation edges from plugin-stamped
metadata (``bsg.edge_hints``, families, TESTED_BY, rationale residual).
"""

from __future__ import annotations

import fnmatch
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from batho_plugin.rule_discovery import _normalize_edge_name
from batho_plugin.rule_match import _entity_usn_tags
from batho_plugin.semantic_tags import (
    _CLEANUP_HINT_TOKENS,
    _REFERENCED_IN_GENERIC_TOKENS,
    _semantic_key_tokens,
    _tokenize_identifier,
)

from batho.core.schemas import (
    ANNOTATION_RELATIONS,
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
    entity_is_quarantined,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


_EDGE_HINT_MAX_PER_SOURCE = 50


_FAMILY_EDGE_MAX_DEGREE = 5


_FAMILY_MAX_GROUP = 200


_EDGE_HINT_CONFIDENCE = 0.75


_FAMILY_TAG_CONFIDENCE = 0.80


_FAMILY_IMPLICIT_CONFIDENCE = 0.65


_TESTED_BY_CONFIDENCE = 0.85


_TESTED_BY_NAME_ONLY_CONFIDENCE = 0.65


_RATIONALE_RESIDUAL_CONFIDENCE = 0.75


_HINT_TARGET_MAX = 10


_RATIONALE_RESIDUAL_TARGET_TYPES: frozenset[EntityType] = frozenset(
    {EntityType.FUNCTION, EntityType.METHOD, EntityType.CLASS}
)


@dataclass(frozen=True)
class _EdgeDerivation:
    """Declared confidence + reason for a derived annotation edge type.

    NOTE: this registry is a lookup table only — dispatch is the hand-coded
    pass loops below (edge_hints, same_family_topk, name_affinity,
    enclosing_or_nearest). Adding a new derivation requires wiring a pass,
    not just a registry row.
    """

    edge_type: RelationshipType
    confidence: float
    reason: str


_EDGE_DERIVATIONS: tuple[_EdgeDerivation, ...] = (
    _EdgeDerivation(
        RelationshipType.RATIONALE_FOR,
        _RATIONALE_RESIDUAL_CONFIDENCE,
        "plugin_rationale_tag",
    ),
    # Two SEMANTICALLY_SIMILAR_TO rows would collide in an edge_type-keyed
    # dict — the family pass carries conf+reason in its bucket instead and
    # only TESTED_BY / RATIONALE_FOR read this registry.
    _EdgeDerivation(
        RelationshipType.SEMANTICALLY_SIMILAR_TO,
        _FAMILY_TAG_CONFIDENCE,
        "plugin_family_tag",
    ),
    _EdgeDerivation(
        RelationshipType.TESTED_BY,
        _TESTED_BY_CONFIDENCE,
        "test_naming_affinity",
    ),
)


def _file_stem_lower(fpath: str) -> str:
    """Lowercased file stem (no dir, no extension) — `a/test_foo.py` -> `test_foo`."""
    base = fpath.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0].lower()


def _test_name_bases(entity: Entity) -> set[str]:
    """Convention names a test entity may cover: test_foo -> foo, foo_test -> foo,
    foo.test.py / foo.spec.ts -> foo (applied to file stem AND entity name)."""
    bases: set[str] = set()
    for raw in (
        _file_stem_lower(getattr(entity, "file", "") or ""),
        str(entity.name).lower(),
    ):
        if not raw:
            continue
        if raw.startswith("test_"):
            bases.add(raw[len("test_") :])
        if raw.endswith("_test"):
            bases.add(raw[: -len("_test")])
        for marker in (".test", ".spec"):
            # Anchor: marker must be a full dot-segment — `foo.test`,
            # `foo.test.util` match; `foo.testdata`/`a.specular` do not.
            if raw.endswith(marker):
                bases.add(raw[: -len(marker)])
            elif marker + "." in raw:
                bases.add(raw.split(marker + ".")[0])
    return {b for b in bases if b}


def _resolve_hint_targets(
    hint: dict[str, Any],
    graph: "GraphBackend",
    fqn_index: dict[str, list[str]] | None = None,
    pattern_cache: dict[str, list[str]] | None = None,
) -> list[str]:
    """Resolve one bsg.edge_hints entry to target entity ids (deterministic, capped).

    `fqn_index` / `pattern_cache` are pass-level memoization built once per
    derivation run — without them every hint linearly scans all entities.
    """
    if hint.get("target_entity_id"):
        tid = str(hint["target_entity_id"])
        return [tid] if tid in graph.entities else []
    if hint.get("target_fqn"):
        val = str(hint["target_fqn"])
        return sorted((fqn_index or {}).get(val, ()))[:_HINT_TARGET_MAX]
    if hint.get("target_name_pattern"):
        pat = str(hint["target_name_pattern"]).lower()
        if pattern_cache is not None and pat in pattern_cache:
            return pattern_cache[pat]
        hits = sorted(
            eid
            for eid, e in graph.entities.items()
            if fnmatch.fnmatchcase(str(e.name).lower(), pat)
        )[:_HINT_TARGET_MAX]
        if pattern_cache is not None:
            pattern_cache[pat] = hits
        return hits
    return []


def _rationale_residual_target(
    eid: str, ent: Entity, file_members: list[tuple[str, Entity]]
) -> str | None:
    """Smallest enclosing FUNCTION/METHOD/CLASS, else nearest following symbol —
    mirrors the extractor's `_rationale_target_id` chain for tags applied
    post-extraction (plugins see what extraction could not)."""
    best_enclosing: str | None = None
    best_span: int | None = None
    best_following: str | None = None
    best_gap: int | None = None
    for tid, cand in file_members:
        if tid == eid or cand.type not in _RATIONALE_RESIDUAL_TARGET_TYPES:
            continue
        if cand.start_line <= ent.start_line <= cand.end_line:
            span = cand.end_line - cand.start_line
            if (
                best_span is None
                or span < best_span
                or (span == best_span and tid < str(best_enclosing))
            ):
                best_enclosing, best_span = tid, span
        elif cand.start_line > ent.end_line:
            gap = cand.start_line - ent.end_line
            if (
                best_gap is None
                or gap < best_gap
                or (gap == best_gap and tid < str(best_following))
            ):
                best_following, best_gap = tid, gap
    return best_enclosing or best_following


def _derive_tag_driven_relations(
    graph: "GraphBackend",
    seen: set[tuple[str, str, str]],
    tags_by_entity: dict[str, set[str]],
    key_tokens_by_entity: dict[str, set[str]],
) -> list[Relationship]:
    """Materialize declared annotation edges from plugin-applied tags/metadata.

    Registry-driven (`_EDGE_DERIVATIONS`) plus explicit `metadata["bsg.edge_hints"]`
    resolution — plugins mint declarative edges via the existing `metadata`
    action with no schema change. Hint types are restricted to
    ANNOTATION_RELATIONS so a generated rule can never forge structural edges.
    """
    derivations = {d.edge_type: d for d in _EDGE_DERIVATIONS}
    out: list[Relationship] = []

    def _emit(
        source_id: str,
        target_id: str,
        rel_type: RelationshipType,
        reason: str,
        confidence: float,
    ) -> bool:
        if source_id == target_id:
            return False
        if source_id not in graph.entities or target_id not in graph.entities:
            return False
        key = (source_id, target_id, rel_type.name)
        if key in seen:
            return False
        seen.add(key)
        out.append(
            Relationship(
                source_id=source_id,
                target_id=target_id,
                type=rel_type,
                metadata={
                    "semantic": True,
                    "edge_class": "annotation",
                    "source": "tag_postpass",
                    "reason": reason,
                },
                confidence=confidence,
            )
        )
        return True

    # File grouping shared by the enclosing_or_nearest selector.
    ents_by_file: dict[str, list[tuple[str, Entity]]] = defaultdict(list)
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        ents_by_file[getattr(ent, "file", "") or ""].append((eid, ent))
    for members in ents_by_file.values():
        members.sort(key=lambda item: (item[1].start_line, item[0]))

    # --- Pass 1: explicit bsg.edge_hints (declarative, annotation-only) ---
    # RUL-06: one-time indexes — without them each hint linearly scans all
    # entities (O(hints × N), quadratic when hints ~ N).
    fqn_index: dict[str, list[str]] = defaultdict(list)
    for _eid in sorted(graph.entities):
        _ent = graph.entities[_eid]
        fqn_index[getattr(_ent, "fqn", "")].append(_eid)
    pattern_cache: dict[str, list[str]] = {}
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        # RUL-04: same quarantine guard as passes 2-4 — a quarantined source
        # must not emit edges, nor a quarantined target receive them.
        if entity_is_quarantined(eid, md):
            continue
        hints = md.get("bsg.edge_hints")
        if not isinstance(hints, list):
            continue
        resolved = 0
        for hint in hints:
            if resolved >= _EDGE_HINT_MAX_PER_SOURCE:
                break
            if not isinstance(hint, dict):
                continue
            type_name = str(hint.get("type") or "").upper()
            rel_type = next(
                (t for t in ANNOTATION_RELATIONS if t.name == type_name), None
            )
            if rel_type is None:
                continue  # annotation-only: structural type names are rejected
            confidence = _EDGE_HINT_CONFIDENCE
            raw_conf = hint.get("confidence")
            if isinstance(raw_conf, (int, float)):
                confidence = max(0.1, min(0.95, float(raw_conf)))
            for tid in _resolve_hint_targets(hint, graph, fqn_index, pattern_cache):
                if resolved >= _EDGE_HINT_MAX_PER_SOURCE:
                    break
                tmd = graph.entities[tid].metadata
                if not isinstance(tmd, dict):
                    tmd = {}
                if entity_is_quarantined(tid, tmd):
                    continue
                if _emit(eid, tid, rel_type, "edge_hint", confidence):
                    resolved += 1

    # --- Pass 2: semantic-family similarity (directory-bounded, top-K) ---
    families: dict[str, tuple[float, list[str]]] = {}
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue  # ghosts/noise never enter similarity edges
        fam_val = md.get("bsg.semantic_family")
        fams: list[str] = (
            [str(fam_val)]
            if isinstance(fam_val, str) and fam_val.strip()
            else (
                [str(v) for v in fam_val if str(v).strip()]
                if isinstance(fam_val, list)
                else []
            )
        )
        for fam in fams:
            key = f"key::{fam.strip()}"
            conf, _reason, members = families.get(
                key, (_FAMILY_TAG_CONFIDENCE, "plugin_family_tag", [])
            )
            members.append(eid)
            families[key] = (conf, "plugin_family_tag", members)
        if not fams and "semantic_family" in tags_by_entity.get(eid, set()):
            conf, _reason, members = families.get(
                "__tag__", (_FAMILY_IMPLICIT_CONFIDENCE, "family_tag_no_key", [])
            )
            members.append(eid)
            families["__tag__"] = (conf, "family_tag_no_key", members)

    for fam_key in sorted(families):
        # RUL-03: the reason rides with the bucket — the edge_type-keyed
        # derivations dict collapsed the two SEMANTICALLY_SIMILAR_TO rows,
        # so an explicit-key family would have been stamped
        # 'family_tag_no_key' instead of 'plugin_family_tag'.
        fam_conf, fam_reason, members = families[fam_key]
        by_scope: dict[str, list[str]] = defaultdict(list)
        for eid in members:
            fpath = getattr(graph.entities[eid], "file", "") or ""
            scope = fpath.rsplit("/", 1)[0] if "/" in fpath else "."
            by_scope[scope].append(eid)
        for scope in sorted(by_scope):
            scoped = sorted(by_scope[scope])[:_FAMILY_MAX_GROUP]
            if len(scoped) < 2:
                continue
            scored: list[tuple[int, str, str]] = []
            for i, a in enumerate(scoped):
                ta = key_tokens_by_entity.get(a, set())
                for b in scoped[i + 1 :]:
                    shared = len(ta & key_tokens_by_entity.get(b, set()))
                    if shared:
                        scored.append((shared, a, b))
            scored.sort(key=lambda s: (-s[0], s[1], s[2]))
            degree: dict[str, int] = {}
            for _shared, a, b in scored:
                if (
                    degree.get(a, 0) >= _FAMILY_EDGE_MAX_DEGREE
                    or degree.get(b, 0) >= _FAMILY_EDGE_MAX_DEGREE
                ):
                    continue
                if _emit(
                    a,
                    b,
                    RelationshipType.SEMANTICALLY_SIMILAR_TO,
                    fam_reason,
                    fam_conf,
                ):
                    degree[a] = degree.get(a, 0) + 1
                    degree[b] = degree.get(b, 0) + 1

    # --- Pass 3: TESTED_BY (computed naming + import/call affinity) ---
    deriv = derivations[RelationshipType.TESTED_BY]
    direct: set[tuple[str, str]] = {
        (str(r.source_id), str(r.target_id))
        for r in graph.relationships
        if _relationship_type_name(r) in {"IMPORTS", "CALLS", "USES"}
    }
    name_index: dict[str, list[str]] = defaultdict(list)
    stem_index: dict[str, list[str]] = defaultdict(list)
    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        name_index[str(ent.name).lower()].append(eid)
        stem = _file_stem_lower(getattr(ent, "file", "") or "")
        if stem:
            stem_index[stem].append(eid)

    for eid in sorted(graph.entities):
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue
        bases = _test_name_bases(ent)
        if not bases:
            continue
        targets: set[str] = set()
        for base in bases:
            targets.update(name_index.get(base, ()))
            targets.update(stem_index.get(base, ()))
        for tid in sorted(targets)[:_EDGE_HINT_MAX_PER_SOURCE]:
            tgt = graph.entities[tid]
            if _test_name_bases(tgt):
                continue  # never link test -> test
            tmd = tgt.metadata if isinstance(tgt.metadata, dict) else {}
            if entity_is_quarantined(tid, tmd):
                continue  # never link test -> ghost/noise
            conf = (
                deriv.confidence
                if (eid, tid) in direct
                else _TESTED_BY_NAME_ONLY_CONFIDENCE
            )
            _emit(eid, tid, RelationshipType.TESTED_BY, deriv.reason, conf)

    # --- Pass 4: rationale residual (plugin tags extraction could not see) ---
    deriv = derivations[RelationshipType.RATIONALE_FOR]
    rationale_sources = {s for s, _t, ty in seen if ty == "RATIONALE_FOR"}
    for eid in sorted(graph.entities):
        if eid in rationale_sources:
            continue
        ent = graph.entities[eid]
        md = ent.metadata if isinstance(ent.metadata, dict) else {}
        if entity_is_quarantined(eid, md):
            continue  # quarantined comments/docs never emit rationale edges
        if not md.get("bsg.rationale") and "rationale" not in tags_by_entity.get(
            eid, set()
        ):
            continue
        target = _rationale_residual_target(
            eid, ent, ents_by_file.get(getattr(ent, "file", "") or "", [])
        )
        if target:
            _emit(
                eid,
                target,
                RelationshipType.RATIONALE_FOR,
                deriv.reason,
                deriv.confidence,
            )

    return out


def _relationship_type_name(relation: Any) -> str:
    rel_type = getattr(relation, "type", "")
    if hasattr(rel_type, "name"):
        return _normalize_edge_name(str(rel_type.name))
    return _normalize_edge_name(str(rel_type))


def _relationship_sort_key(relation: Any) -> tuple[str, str, str, str]:
    """Canonical input-relationship order for deterministic derivations."""
    metadata = getattr(relation, "metadata", None)
    if isinstance(metadata, dict):
        metadata_key = repr(sorted((str(k), repr(v)) for k, v in metadata.items()))
    else:
        metadata_key = ""
    return (
        str(getattr(relation, "source_id", "")),
        str(getattr(relation, "target_id", "")),
        _relationship_type_name(relation),
        metadata_key,
    )


def _looks_like_cleanup_target(entity: Entity) -> bool:
    tokens = _tokenize_identifier(entity.name)
    if entity.signature:
        tokens.update(_tokenize_identifier(entity.signature))
    return bool(tokens.intersection(_CLEANUP_HINT_TOKENS))


def _derive_semantic_relations(graph: "GraphBackend") -> list[Relationship]:
    semantic_relations: list[Relationship] = []
    tags_by_entity = {
        entity_id: _entity_usn_tags(graph.entities[entity_id])
        for entity_id in sorted(graph.entities)
    }
    key_tokens_by_entity = {
        entity_id: _semantic_key_tokens(graph.entities[entity_id].name)
        for entity_id in sorted(graph.entities)
    }
    seen = {
        (str(rel.source_id), str(rel.target_id), _relationship_type_name(rel))
        for rel in graph.relationships
    }

    def _add(
        source_id: str, target_id: str, rel_type: RelationshipType, reason: str
    ) -> None:
        if source_id == target_id:
            return
        if source_id not in graph.entities or target_id not in graph.entities:
            return

        key = (source_id, target_id, rel_type.name)
        if key in seen:
            return

        seen.add(key)
        semantic_relations.append(
            Relationship(
                source_id=source_id,
                target_id=target_id,
                type=rel_type,
                metadata={"semantic": True, "reason": reason},
            )
        )

    for relation in sorted(graph.relationships, key=_relationship_sort_key):
        source_id = str(getattr(relation, "source_id", ""))
        target_id = str(getattr(relation, "target_id", ""))
        if source_id not in graph.entities or target_id not in graph.entities:
            continue

        source_tags = tags_by_entity.get(source_id, set())
        target_tags = tags_by_entity.get(target_id, set())
        rel_type_name = _relationship_type_name(relation)

        if rel_type_name in {"CALLS", "IMPORTS", "USES"}:
            if "apiboundary" in target_tags:
                _add(
                    source_id,
                    target_id,
                    RelationshipType.DEPENDS_ON_API,
                    "depends_on_api",
                )

            if "apiboundary" in source_tags and "authmiddleware" in target_tags:
                _add(
                    source_id, target_id, RelationshipType.WRAPPED_BY, "wrapped_by_auth"
                )

            if "loopstatement" in source_tags and "databaseexecution" in target_tags:
                # T15: forward CONTAINS (loop contains db) replaces the
                # deprecated CONTAINED_WITHIN inverse edge.
                _add(
                    source_id,
                    target_id,
                    RelationshipType.CONTAINS,
                    "db_inside_loop_call",
                )

            if "resourceallocation" in source_tags:
                target_entity = graph.get_entity(target_id)
                if target_entity is not None and _looks_like_cleanup_target(
                    target_entity
                ):
                    _add(
                        source_id,
                        target_id,
                        RelationshipType.CLEANED_BY,
                        "resource_cleanup_call",
                    )

            if (
                "environmentvariable" in source_tags
                and "infrastructureconfig" in target_tags
            ):
                # T15: forward READS (infra reads env) replaces the deprecated
                # REFERENCED_IN inverse edge.
                _add(
                    target_id,
                    source_id,
                    RelationshipType.READS,
                    "env_to_infra_reference",
                )

            if (
                "environmentvariable" in target_tags
                and "infrastructureconfig" in source_tags
            ):
                _add(
                    source_id,
                    target_id,
                    RelationshipType.READS,
                    "env_to_infra_reference",
                )

        if rel_type_name == "CONTAINS":
            if "loopstatement" in source_tags and "databaseexecution" in target_tags:
                # T15: the triggering CONTAINS edge already encodes this
                # relationship; keep the semantic marker via a forward-type
                # edge (deduped against the existing triple by _add).
                _add(
                    source_id,
                    target_id,
                    RelationshipType.CONTAINS,
                    "db_inside_loop_scope",
                )

    infra_entities = sorted(graph.entity_ids_by_type(EntityType.INFRASTRUCTURE_CONFIG))
    env_entities = sorted(graph.entity_ids_by_type(EntityType.ENVIRONMENT_VARIABLE))

    infra_token_index: dict[str, set[str]] = defaultdict(set)
    infra_tokens_by_id: dict[str, set[str]] = {}
    for infra_id in infra_entities:
        infra_tokens = key_tokens_by_entity.get(infra_id, set())
        infra_tokens_by_id[infra_id] = infra_tokens
        for token in infra_tokens:
            infra_token_index[token].add(infra_id)

    scored_env_cache: dict[tuple[str, ...], list[str]] = {}

    for env_id in env_entities:
        env_tokens = key_tokens_by_entity.get(env_id, set())
        env_key = tuple(sorted(env_tokens))
        best_infra = scored_env_cache.get(env_key)

        if best_infra is None:
            candidate_infra: set[str] = set()
            for token in env_tokens:
                candidate_infra.update(infra_token_index.get(token, set()))

            scored_candidates: list[tuple[int, str]] = []
            for infra_id in candidate_infra:
                infra_tokens = infra_tokens_by_id.get(infra_id, set())
                shared = env_tokens.intersection(infra_tokens)
                if not shared:
                    continue

                strong = {
                    token
                    for token in shared
                    if len(token) >= 4 and token not in _REFERENCED_IN_GENERIC_TOKENS
                }

                # Guardrails: require either multiple shared tokens or at least one
                # non-generic strong token to avoid REFERENCED_IN fan-out.
                if len(shared) < 2 and not strong:
                    continue

                score = (len(shared) * 10) + len(strong)
                scored_candidates.append((score, infra_id))

            best_infra = [
                infra_id
                for _, infra_id in sorted(
                    scored_candidates, key=lambda item: (-item[0], item[1])
                )[:3]
            ]
            scored_env_cache[env_key] = best_infra

        for infra_id in best_infra:
            # T15: forward READS (infra reads env) replaces the deprecated
            # REFERENCED_IN inverse edge.
            _add(infra_id, env_id, RelationshipType.READS, "env_name_overlap")

    # T04 (batho-calibrate): tag-driven annotation-edge derivations — plugin
    # tags, bsg.edge_hints, family similarity, TESTED_BY, rationale residual.
    # Shares `seen` so derived edges dedupe against extracted AND overlay edges.
    semantic_relations.extend(
        _derive_tag_driven_relations(graph, seen, tags_by_entity, key_tokens_by_entity)
    )

    return semantic_relations


def _append_semantic_relations(
    graph: "GraphBackend", relations: list[Relationship]
) -> int:
    if not relations:
        return 0

    existing = {
        (str(rel.source_id), str(rel.target_id), _relationship_type_name(rel))
        for rel in graph.relationships
    }

    added = 0
    for relation in relations:
        key = (
            relation.source_id,
            relation.target_id,
            _relationship_type_name(relation),
        )
        if key in existing:
            continue

        existing.add(key)
        graph.add_relationship(relation)
        added += 1

    return added
