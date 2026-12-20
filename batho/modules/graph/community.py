"""Community detection — deterministic seeded clustering (Level-1 v2).

Builds a weighted graph from InMemoryGraph relationships, runs seeded
Leiden (graspologic-native, MIT, optional `community` extra) or Louvain
(networkx core, zero-dependency fallback) community detection, and
produces Community summaries for MCP output.
weighted edges → super-hub exclusion → stranded-node separation → seeded
clustering → recursive oversize split (max_cluster_size, node tree T15) →
superhub + stranded reattachment → small-community absorption (relative
density → file/dir majority) → isolate attachment → connectivity check.

Uses networkx (BSD-3-Clause) and graspologic-native (MIT)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from batho.core.schemas import EntityType, RelationshipType, entity_is_quarantined

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend

LOGGER = structlog.get_logger(__name__)

# T4/T5 boundary: only structural edge kinds feed community detection.
# Annotation edges (RATIONALE_FOR) and any future inferred/heuristic relation
# type must not shape communities — they annotate the graph, they are not
# structure. Default-deny: new relation kinds are excluded until added here.
_CLUSTERING_RELATIONS: frozenset[RelationshipType] = frozenset(
    {
        RelationshipType.CALLS,
        RelationshipType.IMPORTS,
        RelationshipType.CONTAINS,
        RelationshipType.INHERITS,
        RelationshipType.IMPLEMENTS,
        RelationshipType.READS,
        RelationshipType.WRITES,
    }
)

# T4 §2 defaults — duplicated from CommunityDetectionConfig so community.py
# works when callers pass a partial dict. A weight of 0 excludes the kind
# from clustering input (CONTAINS encodes file layout, not coupling).
_DEFAULT_EDGE_WEIGHTS: dict[str, float] = {
    "CALLS": 3.0,
    "INHERITS": 3.0,
    "IMPLEMENTS": 3.0,
    "IMPORTS": 2.0,
    "READS": 1.0,
    "WRITES": 1.0,
    "CONTAINS": 0.0,
}

_DEFAULT_GENERIC_DIR_BLOCKLIST: tuple[str, ...] = (
    "src", "lib", "app", "core", "utils",
    "common", "shared", "helpers", "test", "tests",
)


def _relationship_sort_key(rel: Any) -> tuple[str, str, str, float]:
    """Canonical total order for clustering input relationships.

    Endpoints are normalized to (lo, hi) so reversed-orientation duplicates
    contribute in the same accumulation order; relation kind and confidence
    complete the deterministic order.
    """
    src = str(getattr(rel, "source_id", ""))
    tgt = str(getattr(rel, "target_id", ""))
    lo, hi = (src, tgt) if src <= tgt else (tgt, src)
    rel_type = getattr(rel, "type", None)
    type_name = getattr(rel_type, "name", str(rel_type))
    conf = getattr(rel, "confidence", None)
    conf_val = 1.0 if conf is None else float(conf)
    return (lo, hi, str(type_name), conf_val)


@dataclass
class Community:
    """A detected community of code entities."""
    id: int
    name: str
    entity_count: int
    file_count: int
    top_entities: list[str] = field(default_factory=list)
    description: str = ""
    file_paths: list[str] = field(default_factory=list)
    member_entity_ids: list[str] = field(default_factory=list)
    # NOTE (schema-compat name): despite the field name, `is_singleton` means
    # "below community_detection.min_community_entities AND unmergeable into a
    # neighbor" — i.e. a flagged small community kept as-is. It does NOT mean
    # "exactly 1 member": a 2-member community can have is_singleton=True when
    # min_community_entities is 3. The persisted communities.ipc column name is
    # unchanged to avoid schema churn; consumers must read it as
    # "small/unmergeable", not "single-member".
    is_singleton: bool = False
    # Level-1/Level-2: id of the community this row's members were merged
    # into. Always None in deterministic detection output (absorbed small
    # communities emit no row); populated by the `batho communities apply`
    # applier when an agent-approved merge folds one row into another.
    absorbed_into: int | None = None
    # T4: deterministic heuristic label (dir-dominant / c-TF-IDF / common
    # affix / hub / fallback). Separate from `name` so a future LLM pass can
    # upgrade it without schema churn.
    heuristic_label: str = ""
    # T15: hierarchy — parent_id points at the containing community row
    # (None = top-level); level 0 = top, +1 per split depth, +1 more under
    # a domain-grouping tier.
    parent_id: int | None = None
    level: int = 0
    # Optional post-build labels (persisted columns; populated by
    # `batho communities apply` from agent-authored decisions, never by detection).
    llm_label: str = ""
    label_source: str = ""
    label_input_hash: str = ""
    label_model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "community_id": self.id,
            "name": self.name,
            "entity_count": self.entity_count,
            "file_count": self.file_count,
            "top_entities": self.top_entities,
            "description": self.description,
            "file_paths": self.file_paths,
            "member_entity_ids": self.member_entity_ids,
            "is_singleton": self.is_singleton,
            "absorbed_into": self.absorbed_into,
            "heuristic_label": self.heuristic_label,
            "parent_id": self.parent_id,
            "level": self.level,
            "llm_label": self.llm_label or None,
            "label_source": self.label_source or None,
            "label_input_hash": self.label_input_hash or None,
            "label_model": self.label_model or None,
        }


def _sample_graph_by_files(graph: "GraphBackend", sample_threshold: int) -> tuple[set[str], list[Any]]:
    """Sample graph by retaining whole files until entity count <= sample_threshold.

    Files are greedily kept in descending order of entity count, which preserves
    intra-file structure while capping memory use.

    Returns:
        A set of kept entity IDs and the filtered relationships.
    """
    from collections import defaultdict

    entities_by_file: dict[str, list[str]] = defaultdict(list)
    for eid, ent in graph.entities.items():
        entities_by_file[getattr(ent, "file", "")].append(eid)

    # Sort files by entity count descending, then path asc; keep whole files
    # until under threshold. Canonical tie-break makes sampling independent
    # of entity iteration order.
    sorted_files = sorted(
        entities_by_file.items(),
        key=lambda item: (-len(item[1]), item[0]),
    )
    kept_ids: set[str] = set()
    running_total = 0
    for _, eids in sorted_files:
        count = len(eids)
        if running_total + count > sample_threshold and kept_ids:
            break
        kept_ids.update(eids)
        running_total += count

    filtered_rels = sorted(
        (
            rel for rel in graph.relationships
            if rel.type in _CLUSTERING_RELATIONS
            and rel.source_id in kept_ids
            and rel.target_id in kept_ids
        ),
        key=_relationship_sort_key,
    )
    return kept_ids, filtered_rels


def detect_communities(graph: "GraphBackend", config: dict[str, Any] | None = None) -> list[Community]:
    """Detect communities in the code graph using seeded clustering.

    Args:
        graph: Graph backend (InMemoryGraph or ArrowGraph) with entities and
            relationships.
        config: Optional community detection configuration with keys:
            enabled, skip_threshold, sample_threshold, algorithm, seed,
            max_cluster_size, min_community_entities,
            superhub_degree_percentile, edge_weights, domain_grouping.

    Returns:
        List of Community objects in construction order (partition × node
        order); callers that want a ranked view re-sort by entity_count.
    """
    if config is None:
        config = {}
    enabled = bool(config.get("enabled", True))
    skip_threshold = int(config.get("skip_threshold", 200_000))
    sample_threshold = int(config.get("sample_threshold", 100_000))

    if not enabled:
        LOGGER.info("community_detection_disabled_by_config")
        return []

    if not graph.entities or not graph.relationships:
        return []

    # T2-quarantine: `unresolved:` reference stubs are not real symbols —
    # excluding them keeps communities named after first-party code instead
    # of external packages/lockfile fragments, and prevents ghost-dominated
    # singletons. T3 extends the same exclusion to plugin-flagged entities
    # (metadata bsg.noise / bsg.quarantined — generated artifacts, vendored
    # trees, ghost externals). EXTERNAL_SYMBOL entities are pure reference
    # targets (stdlib/third-party) — never community members. At build they
    # carry `file=""` so they were incidentally unattachable isolates, but
    # artifact-rehydrated graphs (patch/plugins_apply) restore a real file
    # path that made them dir-attachable — the type check excludes them on
    # every path. Relationships touching any excluded class are dropped.
    entity_ids_all = {
        eid
        for eid, ent in graph.entities.items()
        if not entity_is_quarantined(eid, getattr(ent, "metadata", None))
        and getattr(ent, "type", None) != EntityType.EXTERNAL_SYMBOL
    }
    if not entity_ids_all:
        return []

    entity_count = len(entity_ids_all)
    if entity_count > skip_threshold:
        LOGGER.warning(
            "community_detection_skipped_large_graph",
            entity_count=entity_count,
            skip_threshold=skip_threshold,
        )
        return []

    kept_ids = entity_ids_all
    if entity_count > sample_threshold:
        LOGGER.info(
            "community_detection_sampling_graph",
            entity_count=entity_count,
            sample_threshold=sample_threshold,
        )
        # _sample_graph_by_files already restricts to _CLUSTERING_RELATIONS
        # with both endpoints kept; intersecting kept_ids with entity_ids_all
        # plus the endpoint re-check below applies the same `unresolved:` stub
        # filter as the non-sampled whitelist — so graph.relationships is
        # scanned exactly once in this branch (ff5104f331c0).
        kept_ids, whitelisted = _sample_graph_by_files(graph, sample_threshold)
        kept_ids &= entity_ids_all
        whitelisted = [
            rel for rel in whitelisted
            if rel.source_id in kept_ids and rel.target_id in kept_ids
        ]
        LOGGER.info(
            "community_detection_sampled_graph",
            kept_entities=len(kept_ids),
            kept_relationships=len(whitelisted),
        )
    else:
        whitelisted = [
            rel for rel in graph.relationships
            if rel.type in _CLUSTERING_RELATIONS
            and rel.source_id in entity_ids_all
            and rel.target_id in entity_ids_all
        ]

    # Canonicalize the clustering input: relationships arrive in extraction/
    # worker completion order in production; sorting here makes adjacency
    # insertion, pair-weight accumulation, and all downstream tie-breaks
    # independent of that order.
    whitelisted = sorted(whitelisted, key=_relationship_sort_key)

    try:
        import networkx as nx
    except ImportError:
        LOGGER.warning("community_detection_deps_missing")
        return []

    # ------------------------------------------------------------------
    # T15: partition into domain groups (optional L0 tier) or run flat.
    # Each partition runs the shared structural pipeline; results carry a
    # node tree (parents + children) instead of a flattened list.
    # ------------------------------------------------------------------
    domain_grouping = bool(config.get("domain_grouping", True))
    partitions: list[tuple[str | None, set[str], list[Any]]] = []
    if domain_grouping:
        groups: dict[str, list[str]] = {}
        for eid in sorted(kept_ids):
            groups.setdefault(_domain_key(graph.entities.get(eid)), []).append(eid)
        # Spec-04 row 12 (corrected): partitions derive from entity-level
        # domain metadata, not directory structure — divergent tags on
        # members of one CONTAINS ownership tree split it across
        # partitions (the CONTAINS edges filtered out below), and
        # per-partition atoms then fragment the tree. Surface the tear;
        # hoisting atom construction above partitioning is the deferred
        # structural fix if entity-level tagging becomes used.
        partition_of = {
            eid: tag for tag, members in groups.items() for eid in members
        }
        cross_partition_ownership = sum(
            1
            for r in whitelisted
            if r.type == RelationshipType.CONTAINS
            and r.source_id in partition_of
            and r.target_id in partition_of
            and partition_of[r.source_id] != partition_of[r.target_id]
        )
        if cross_partition_ownership:
            LOGGER.warning(
                "cross_partition_ownership_edges",
                count=cross_partition_ownership,
            )
        for tag in sorted(groups):
            gset = set(groups[tag])
            grels = [
                r for r in whitelisted
                if r.source_id in gset and r.target_id in gset
            ]
            partitions.append((tag, gset, grels))
    else:
        partitions.append((None, kept_ids, whitelisted))

    communities: list[Community] = []
    next_id = 0
    degree_lookup: dict[str, int] = {}
    for domain_tag, group_ids, group_rels in partitions:
        result = _cluster_partition(
            group_ids, group_rels, config, graph, nx,
            collapse_on_edgeless=domain_tag is not None,
        )
        if result is None:
            result = _ClusterResult.empty(group_ids)
        adjacency = result.adjacency
        for eid, nbrs in adjacency.items():
            degree_lookup[eid] = len(nbrs)

        domain_comm_id: int | None = None
        level_shift = 0
        if domain_tag is not None:
            # L0 domain row: members = every entity attributed to a leaf
            # inside this partition. When the partition had no effective
            # clustering edges, `result` is None → attribute the whole group
            # to the domain row so its entities stay covered and no
            # zero-member row is persisted (COM-01).
            domain_members = sorted(
                result.leaf_of_member if result.leaf_of_member else group_ids
            )
            domain_comm_id = next_id
            next_id += 1
            communities.append(
                _build_community(
                    domain_comm_id,
                    domain_members,
                    graph,
                    adjacency,
                    level=0,
                    parent_id=None,
                    min_size=int(config.get("min_community_entities", 3)),
                    name_override=domain_tag,
                )
            )
            level_shift = 1

        # Emit the partition's node tree in BFS order. Interior nodes →
        # parent rows; surviving leaves → community rows. Merged-away
        # leaves produce no row (their members live under the parent).
        node_row_id: dict[int, int] = {}
        children_map = _children_map(result.nodes)
        for idx, (members, depth, parent_idx) in enumerate(result.nodes):
            has_children = idx in children_map
            final_idx = result.leaf_final.get(idx)
            if not has_children and final_idx is None:
                continue  # leaf merged into a sibling's final set — no row
            row_members = (
                sorted(result.final_sets[final_idx])
                if final_idx is not None
                else sorted(
                    eid
                    for eid, leaf in result.leaf_of_member.items()
                    if leaf in _descendant_leaves(children_map, idx)
                )
            )
            comm_id = next_id
            next_id += 1
            node_row_id[idx] = comm_id
            parent_comm_id = (
                node_row_id.get(parent_idx)
                if parent_idx is not None
                else domain_comm_id
            )
            communities.append(
                _build_community(
                    comm_id,
                    row_members,
                    graph,
                    adjacency,
                    level=depth + level_shift,
                    parent_id=parent_comm_id,
                    min_size=int(config.get("min_community_entities", 3)),
                )
            )

    # T4 §4 deterministic heuristic labels (separate from `name` so a future
    # LLM pass can upgrade without schema churn).
    from batho.modules.graph.community_labels import label_communities

    blocklist = config.get("generic_dir_blocklist")
    if blocklist is None:
        blocklist = list(_DEFAULT_GENERIC_DIR_BLOCKLIST)
    label_communities(
        communities,
        graph.entities,
        lambda eid: degree_lookup.get(eid, 0),
        set(str(d).lower() for d in blocklist),
    )

    LOGGER.info(
        "community_detection_complete",
        communities=len(communities),
        domain_grouping=domain_grouping,
        partitions=len(partitions),
    )
    return communities


_DOMAIN_KEY_PRIORITY = ("bsg.domain", "bsg.service_tag", "bsg.category")


def _domain_key(ent: Any) -> str:
    """Dominant domain tag for an entity (T15 L0 tier).

    Priority: bsg.domain → bsg.service_tag → bsg.category. List values vote
    lexicographically-first (deterministic); untagged → "(untagged)".

    Tags are entity-level metadata, so members of one CONTAINS ownership
    tree carrying divergent tags land in different partitions and form
    separate per-partition atoms — the cross_partition_ownership_edges
    warning in detect_communities makes that tear observable.
    """
    md = getattr(ent, "metadata", None) or {}
    for key in _DOMAIN_KEY_PRIORITY:
        v = md.get(key)
        if isinstance(v, (list, tuple)):
            if v:
                return str(sorted(str(x) for x in v)[0])
        elif v:
            return str(v)
    return "(untagged)"


def _children_map(nodes: list[tuple[set, int, "int | None"]]) -> dict[int, list[int]]:
    """parent_idx -> [child_idx] for a node list — built once per partition."""
    children: dict[int, list[int]] = {}
    for i, (_, _, p) in enumerate(nodes):
        if p is not None:
            children.setdefault(p, []).append(i)
    return children


def _descendant_leaves(children: dict[int, list[int]], idx: int) -> set[int]:
    """All leaf-node indices under (and including) node idx."""
    leaves: set[int] = set()
    stack = [idx]
    while stack:
        cur = stack.pop()
        kids = children.get(cur)
        if not kids:
            leaves.add(cur)
        else:
            stack.extend(kids)
    return leaves


@dataclass
class _ClusterResult:
    """Result of structural clustering over one partition (T15).

    nodes: node tree in construction order — (members, depth, parent_idx).
        Interior nodes are split parents; leaves are the unit communities.
    final_sets: surviving community member-sets post-merge/attach.
    leaf_final: leaf node idx -> final_sets idx it owns (survived).
    leaf_of_member: eid -> leaf node idx it is attributed to (original leaf
        for clustered members; owning leaf of the absorbing set for merged
        smalls / attached isolates+superhubs).
    """
    nodes: list[tuple[set[str], int, "int | None"]]
    final_sets: list[set[str]]
    leaf_final: dict[int, int]
    leaf_of_member: dict[str, int]
    adjacency: dict[str, dict[str, float]]
    cluster_id_set: set[str]

    @classmethod
    def empty(cls, group_ids: set[str]) -> "_ClusterResult":
        return cls(
            nodes=[],
            final_sets=[],
            leaf_final={},
            leaf_of_member={},
            adjacency={},
            cluster_id_set=set(),
        )


def _leiden_clusters(edges: list[tuple[str, str, float]], seed: int) -> list[set[str]]:
    """graspologic-native Leiden (MIT, optional `community` extra).

    Raises ImportError when the extra is absent — the dispatch site degrades
    to the louvain path with a warning event (once per run).
    """
    import graspologic_native as gn

    _modularity, mapping = gn.leiden(
        edges, seed=seed, use_modularity=True, resolution=1.0, randomness=0.001
    )
    groups: dict[int, set[str]] = {}
    for node, cid in mapping.items():
        groups.setdefault(int(cid), set()).add(node)
    return [groups[cid] for cid in sorted(groups)]


def _louvain_clusters(nx: Any, nx_graph: Any, seed: int) -> list[set[str]]:
    return [
        set(c)
        for c in nx.community.louvain_communities(nx_graph, weight="weight", seed=seed)
    ]


def _greedy_clusters(nx: Any, nx_graph: Any) -> list[set[str]]:
    return [
        set(c)
        for c in nx.community.greedy_modularity_communities(nx_graph, weight="weight")
    ]


def _repair_disconnected(
    sets: list[set[str]], adjacency: dict[str, dict[str, float]]
) -> list[set[str]]:
    """Louvain post-pass: split internally-disconnected communities into
    their connected components — Leiden's connectedness guarantee,
    reproduced deterministically for the fallback path."""
    out: list[set[str]] = []
    for members in sets:
        if len(members) <= 1:
            out.append(members)
            continue
        seen: set[str] = set()
        for start in sorted(members):
            if start in seen:
                continue
            comp = {start}
            seen.add(start)
            stack = [start]
            while stack:
                node = stack.pop()
                for nbr in sorted(adjacency.get(node, {})):
                    if nbr in members and nbr not in seen:
                        seen.add(nbr)
                        comp.add(nbr)
                        stack.append(nbr)
            out.append(comp)
    return out


def _run_clustering(
    algorithm: str,
    nx: Any,
    nx_graph: Any,
    pair_weight: dict[tuple[str, str], float],
    adjacency: dict[str, dict[str, float]],
    cluster_id_set: set[str],
    seed: int,
) -> "tuple[list[set[str]] | None, str]":
    """Top-level clustering dispatch: leiden → louvain fallback → greedy.

    The louvain path additionally repairs internally-disconnected
    communities (Leiden guarantees this natively). Returns the partition
    plus the effective algorithm (leiden may degrade to louvain when the
    `community` extra is not installed).
    """
    if algorithm == "leiden":
        edges = [
            (a, b, w)
            for (a, b), w in sorted(pair_weight.items())
            if a in cluster_id_set and b in cluster_id_set
        ]
        try:
            return _leiden_clusters(edges, seed), "leiden"
        except ImportError:
            LOGGER.warning(
                "community_detection_leiden_unavailable",
                fallback="louvain",
                hint="install the optional extra: pip install 'batho[community]'",
            )
            algorithm = "louvain"
        except Exception as exc:
            LOGGER.warning("community_detection_failed", error=str(exc))
            return None, algorithm
    try:
        if algorithm == "greedy_modularity":
            return _greedy_clusters(nx, nx_graph), "greedy_modularity"
        sets = _louvain_clusters(nx, nx_graph, seed)
    except Exception as exc:
        LOGGER.warning("community_detection_failed", error=str(exc))
        return None, algorithm
    return _repair_disconnected(sets, adjacency), "louvain"


def _cluster_subset(
    algorithm: str,
    nx: Any,
    nx_graph: Any,
    pair_weight: dict[tuple[str, str], float],
    members: set[str],
    seed: int,
) -> list[set[str]]:
    """Re-cluster one oversize community's induced subgraph (T1.3)."""
    member_set = set(members)
    if algorithm == "leiden":
        edges = [
            (a, b, w)
            for (a, b), w in sorted(pair_weight.items())
            if a in member_set and b in member_set
        ]
        if edges:
            try:
                return _leiden_clusters(edges, seed)
            except ImportError:
                pass  # dispatch already warned; degrade to louvain here too
    sub = nx_graph.subgraph(sorted(member_set))
    if algorithm == "greedy_modularity":
        return [
            set(c)
            for c in nx.community.greedy_modularity_communities(sub, weight="weight")
        ]
    return [
        set(c)
        for c in nx.community.louvain_communities(sub, weight="weight", seed=seed)
    ]


# ------------------------------------------------------------------
# Ownership coarsening (spec-04). CONTAINS trees rooted at these types are
# ownership — a body of code plus the members that ARE it. Types absent
# here never root an atom: MODULE/NAMESPACE would glue whole files (the
# layout trap the zero CONTAINS weight guards against), markup kinds
# (SECTION/SETTING/DOCUMENT/ELEMENT) encode document structure, and data
# leaf kinds own nothing meaningful. METHOD/CONSTRUCTOR deliberately widen
# spec DD2's owner list (deviation recorded in the spec): they cover
# classless extraction paths — a method containing nested closures must
# still root an atom; the outermost-eligible-ancestor rule shadows them
# whenever a class ancestor exists.
# ------------------------------------------------------------------
# Staple-eligible atom roots (spec-04 DD2). Beyond DD2's owner list,
# METHOD/CONSTRUCTOR are deliberate root types for classless extraction
# paths (method-rooted closures with no class-type ancestor); when a class
# ancestor exists the outermost-eligible-ancestor rule shadows them, so the
# widening is behavior-inert for class-owned trees. Recorded in spec 04's
# deviation notes.
_STAPLE_ROOT_TYPES: frozenset[EntityType] = frozenset(
    {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.TRAIT,
        EntityType.ENUM,
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CONSTRUCTOR,
    }
)


def _build_ownership_atoms(
    kept_ids: set[str],
    entities: Any,
    whitelisted: list[Any],
) -> dict[str, str]:
    """Map every kept entity id to its ownership-atom root id.

    An atom is the maximal CONTAINS tree whose outermost staple-eligible
    ancestor is the root: a class plus everything it transitively contains
    (methods, nested classes, closures), or a module-level function plus
    its nested closures. Entities with no staple-eligible ancestor are
    singleton atoms mapping to themselves. Deterministic: candidate parent
    conflicts resolve to the lexicographically smallest parent id and
    iteration is sorted throughout.
    """
    candidates: dict[str, list[str]] = {}
    for rel in whitelisted:
        if rel.type != RelationshipType.CONTAINS:
            continue
        src, tgt = rel.source_id, rel.target_id
        if src in kept_ids and tgt in kept_ids:
            candidates.setdefault(tgt, []).append(src)
    parent_of: dict[str, str] = {
        child: sorted(parents)[0] for child, parents in candidates.items()
    }

    atom_of: dict[str, str] = {}
    for eid in sorted(kept_ids):
        chain = [eid]
        seen = {eid}
        cur = eid
        while cur in parent_of:
            nxt = parent_of[cur]
            if nxt in seen:
                break  # defensive: byte-nesting cannot cycle, but never hang
            seen.add(nxt)
            chain.append(nxt)
            cur = nxt
        root = eid
        for anc in reversed(chain):  # outermost first — highest eligible wins
            if getattr(entities.get(anc), "type", None) in _STAPLE_ROOT_TYPES:
                root = anc
                break
        atom_of[eid] = root
    return atom_of


def _atom_member_weights(atom_of: dict[str, str]) -> dict[str, int]:
    """Member count per atom root — the size an atom contributes when it
    participates in community sizing. Singleton atoms weigh 1."""
    weights: dict[str, int] = {}
    for root in atom_of.values():
        weights[root] = weights.get(root, 0) + 1
    return weights


def _expand_atom_sets(
    final_sets: list[set[str]],
    member_of: dict[str, int],
    atom_of: dict[str, str],
) -> tuple[list[set[str]], dict[str, int]]:
    """Spec-04 expansion: atom ids → member entity ids, plus the permanent
    fragmentation/coverage regression monitor.

    Members of one atom share the atom's final set and leaf attribution,
    so same-tree fragmentation is impossible by construction —
    `fragmented_atoms` can only be nonzero if the expansion itself
    regresses (cheap guard, kept correct by construction). `dropped_atoms`
    is the primary coverage signal: multi-member atoms whose root never
    entered a final set silently lost every member from the output —
    structurally zero once the residual-materialization fallback covers
    every partition input.
    """
    members_of_atom: dict[str, list[str]] = {}
    for eid, root in atom_of.items():
        members_of_atom.setdefault(root, []).append(eid)

    dropped = 0
    multi = 0
    single = 0
    dropped_single = 0
    for root in sorted(members_of_atom):
        members = members_of_atom[root]
        if len(members) <= 1:
            single += 1
            if root not in member_of:
                dropped_single += 1
            continue
        multi += 1
        if root not in member_of:
            dropped += 1

    expanded_sets = [
        {e for atom in sorted(aset) for e in members_of_atom.get(atom, (atom,))}
        for aset in final_sets
    ]
    expanded_member_of = {
        e: fi
        for atom, fi in sorted(member_of.items())
        for e in sorted(members_of_atom.get(atom, (atom,)))
    }

    fragmented = 0
    for root in sorted(members_of_atom):
        members = members_of_atom[root]
        if len(members) <= 1:
            continue
        if len({expanded_member_of.get(e) for e in members}) > 1:
            fragmented += 1
    LOGGER.info(
        "ownership_coarsening",
        atoms=len(members_of_atom),
        multi_member_atoms=multi,
        single_member_atoms=single,
        fragmented_atoms=fragmented,
        dropped_atoms=dropped,
        dropped_single_member_atoms=dropped_single,
        compression=round(len(atom_of) / max(len(members_of_atom), 1), 2),
    )
    return expanded_sets, expanded_member_of


def _residual_partition_result(
    residual_ids: list[str],
    isolate_ids: list[str],
    adjacency: dict[str, dict[str, float]],
    atom_of: dict[str, str],
    coarsen: bool,
) -> "_ClusterResult":
    """Fallback materialization when the clusterable set is empty.

    Two input shapes land here: pure hub-and-spoke stars (the superhub
    filter removed the hub and stranded every leaf) and partitions whose
    only atoms are true isolates (intra-atom self-loops collapsed all
    coupling edges). Abandoning the partition silently dropped every
    member from the output. Instead, emit one community per residual
    connected component (hub + leaves stay together) and one singleton
    row per isolate atom, so the coverage invariant — every input atom in
    exactly one output row — holds for every partition.
    """
    residual_set = set(residual_ids)
    groups: list[set[str]] = []
    seen: set[str] = set()
    for start in residual_ids:
        if start in seen:
            continue
        comp = {start}
        seen.add(start)
        stack = [start]
        while stack:
            node = stack.pop()
            for nbr in sorted(adjacency.get(node, {})):
                if nbr in residual_set and nbr not in seen:
                    seen.add(nbr)
                    comp.add(nbr)
                    stack.append(nbr)
        groups.append(comp)
    for eid in isolate_ids:
        groups.append({eid})

    LOGGER.info(
        "community_residual_materialization",
        residual_atoms=len(residual_ids),
        isolates=len(isolate_ids),
        communities=len(groups),
    )

    nodes: list[tuple[set[str], int, "int | None"]] = []
    final_sets: list[set[str]] = []
    member_of: dict[str, int] = {}
    for members in groups:
        nodes.append((set(members), 0, None))
        idx = len(final_sets)
        final_sets.append(set(members))
        for eid in members:
            member_of[eid] = idx
    if coarsen:
        final_sets, member_of = _expand_atom_sets(final_sets, member_of, atom_of)
    # Leaf node idx == final_sets idx throughout this path.
    leaf_final = {i: i for i in range(len(final_sets))}
    leaf_of_member = {eid: fi for eid, fi in member_of.items()}
    return _ClusterResult(
        nodes=nodes,
        final_sets=final_sets,
        leaf_final=leaf_final,
        leaf_of_member=leaf_of_member,
        adjacency=adjacency,
        cluster_id_set=set(),
    )


def _cluster_partition(
    kept_ids: set[str],
    whitelisted: list[Any],
    config: dict[str, Any],
    graph: "GraphBackend",
    nx: Any,
    collapse_on_edgeless: bool = False,
) -> "_ClusterResult | None":
    """Structural clustering over one partition of the entity set.

    Weighted edges → super-hub exclusion → stranded-node separation →
    seeded clustering (leiden/louvain/greedy per config) → recursive
    oversize split (max_cluster_size, recorded as a node tree, T15) →
    superhub + stranded reattachment → small-community absorption
    (relative density → file/dir majority) → isolate attachment →
    connectivity check. Returns None when the partition has no
    clusterable edges (callers decide whether to emit a bare domain row).
    """
    # ------------------------------------------------------------------
    # T4 §2: weighted input. Edge weight =
    #   community_detection.edge_weights[kind] × call-site multiplicity × confidence.
    # Multiplicity and confidence fold into the per-pair sum: N duplicate
    # CALLS edges between a pair accumulate N × kind_weight × confidence.
    # Kinds with weight 0 (CONTAINS by default) are excluded from the input.
    # ------------------------------------------------------------------
    edge_weights = dict(_DEFAULT_EDGE_WEIGHTS)
    cfg_weights = config.get("edge_weights")
    if isinstance(cfg_weights, dict):
        edge_weights.update(
            {str(k).upper(): float(v) for k, v in cfg_weights.items()}
        )

    # Spec-04 ownership coarsening: collapse every ownership tree (outermost
    # staple-eligible CONTAINS root plus its transitive members) into one
    # indivisible atom BEFORE clustering input is built. Both endpoints of
    # every edge map through `atom_of`; intra-atom edges collapse into
    # self-loops and are skipped by the existing `a == b` guard. The whole
    # downstream pipeline (superhubs → clustering → reattachment →
    # absorption) operates on atom ids unchanged; members expand back only
    # when final_sets materialize. Atoms are partition-local — ownership is
    # intra-file and partitions never split a file's entities across two
    # calls in practice; a degenerate cross-partition tree simply forms
    # separate atoms, matching pre-coarsening semantics.
    coarsen = bool(config.get("ownership_coarsening", True))
    atom_of: dict[str, str] = {}
    atom_weight: dict[str, int] = {}
    if coarsen:
        atom_of = _build_ownership_atoms(kept_ids, graph.entities, whitelisted)
        atom_weight = _atom_member_weights(atom_of)

    pair_weight: dict[tuple[str, str], float] = {}
    adjacency: dict[str, dict[str, float]] = {}
    for rel in sorted(whitelisted, key=_relationship_sort_key):
        kind_w = edge_weights.get(rel.type.name, 0.0)
        if kind_w <= 0:
            continue
        a, b = rel.source_id, rel.target_id
        if coarsen:
            a = atom_of.get(a, a)
            b = atom_of.get(b, b)
        if a == b:
            continue
        _conf = getattr(rel, "confidence", None)
        conf = 1.0 if _conf is None else float(_conf)
        if conf <= 0:
            continue  # explicit zero-confidence edge — no clustering weight
        key = (a, b) if a < b else (b, a)
        pair_weight[key] = pair_weight.get(key, 0.0) + kind_w * conf
        adjacency.setdefault(a, {})[b] = adjacency.get(a, {}).get(b, 0.0) + kind_w * conf
        adjacency.setdefault(b, {})[a] = adjacency.get(b, {}).get(a, 0.0) + kind_w * conf

    # Canonical insertion order for every downstream consumer: networkx
    # edge insertion, clustering edges, reattachment, absorption, and
    # adjacency-driven graph walks all read these dicts in order.
    pair_weight = dict(sorted(pair_weight.items()))
    adjacency = {
        node: dict(sorted(nbrs.items()))
        for node, nbrs in sorted(adjacency.items())
    }

    # COM-01 (restored for the domain tier): a partition with NO clusterable
    # (nonzero-weight) intra-partition edges is ONE community. The residual
    # per-atom materialization below is the FLAT-case contract (dropping rows
    # loses coverage there); for a domain partition it emitted one singleton
    # per entity for edge-less domains (project_metadata 202, cicd 254 — the
    # 925-community pathology). The caller collapses to the bare domain row.
    if collapse_on_edgeless and not pair_weight:
        return None

    # §1 input stats — measured on the effective (weight>0) input so the
    # isolate count reflects what clustering actually sees. Spec-04: the
    # clustering universe is atom-space — connected/ isolate accounting must
    # key entities through atom_of or every non-root member would masquerade
    # as an isolate. `input_entities`/`input_atoms` report both resolutions.
    connected_ids = set(adjacency)
    keyed_ids = (
        {atom_of.get(e, e) for e in kept_ids} if coarsen else kept_ids
    )
    isolate_ids = sorted(eid for eid in keyed_ids if eid not in connected_ids)
    comp_sizes = _component_sizes(connected_ids, adjacency)
    LOGGER.info(
        "community_input_stats",
        input_entities=len(kept_ids),
        input_atoms=len(keyed_ids),
        input_edges=len(pair_weight),
        isolates=len(isolate_ids),
        components=len(comp_sizes),
        component_size_histogram=_size_histogram(comp_sizes),
    )

    # §2 super-hub exclusion: drop god-nodes above the degree percentile
    # before detection; they reattach by max shared weight BEFORE
    # small-community absorption, so absorption can follow the hub into
    # its community.
    superhub_pct = float(config.get("superhub_degree_percentile", 99.0))
    degrees = sorted(len(adjacency[eid]) for eid in connected_ids)
    cutoff_idx = min(len(degrees) - 1, int((superhub_pct / 100.0) * len(degrees)))
    degree_cutoff = degrees[max(cutoff_idx, 0)] if degrees else 0
    superhubs = sorted(
        eid for eid in connected_ids
        if len(adjacency[eid]) > degree_cutoff and degree_cutoff > 0
    )
    superhub_set = set(superhubs)

    # §2b stranded-node separation (Level-1 stranding fix): non-hub nodes
    # whose every remaining edge points at a removed hub have no
    # clusterable input — clustering them emits 1-entity communities (the
    # 425-row pathology measured on this repo). They reattach by max
    # shared weight (their hub's community) after clustering, with
    # file/dir-majority fallback.
    stranded_ids = sorted(
        eid
        for eid in connected_ids - superhub_set
        if not any(nbr not in superhub_set for nbr in adjacency[eid])
    )
    cluster_ids = sorted(connected_ids - superhub_set - set(stranded_ids))
    cluster_id_set = set(cluster_ids)
    if not cluster_ids:
        # Residual materialization: never abandon a non-empty partition.
        # Pure stars (hub superhub-filtered, every leaf stranded) and
        # isolate-only partitions (intra-atom self-loops collapsed all
        # coupling edges) still owe every input atom exactly one output
        # row — the early return that used to sit here dropped them all.
        return _residual_partition_result(
            sorted(superhub_set | set(stranded_ids)),
            isolate_ids,
            adjacency,
            atom_of,
            coarsen,
        )

    algorithm = str(config.get("algorithm") or "leiden")
    if algorithm not in ("leiden", "louvain", "greedy_modularity"):
        LOGGER.warning(
            "community_detection_unknown_algorithm",
            algorithm=algorithm,
            fallback="leiden",
        )
        algorithm = "leiden"
    seed = int(config.get("seed", 0xDEADBEEF))
    max_cluster_size = max(2, int(config.get("max_cluster_size", 50)))

    nx_graph = nx.Graph()
    nx_graph.add_nodes_from(cluster_ids)
    nx_graph.add_weighted_edges_from(
        (a, b, w)
        for (a, b), w in sorted(pair_weight.items())
        if a in cluster_id_set and b in cluster_id_set
    )

    def _flat_residual_fallback() -> "_ClusterResult":
        return _residual_partition_result(
            sorted(connected_ids),
            isolate_ids,
            adjacency,
            atom_of,
            coarsen,
        )

    if nx_graph.number_of_edges() == 0:
        if collapse_on_edgeless:
            return None
        return _flat_residual_fallback()

    base_sets, algorithm = _run_clustering(
        algorithm, nx, nx_graph, pair_weight, adjacency, cluster_id_set, seed
    )
    if not base_sets:
        if collapse_on_edgeless:
            return None
        return _flat_residual_fallback()

    # ------------------------------------------------------------------
    # T15 node tree: interior nodes → parent rows; leaves → community
    # rows. Oversize communities re-cluster recursively (configured
    # algorithm) until every leaf fits max_cluster_size (depth cap 2).
    # Spec-04: sizes are member-weighted — an atom counts its full member
    # count, never 1, because the size cap exists for entity-scale
    # comprehensibility; atoms themselves remain indivisible (recursion
    # subdivides around them).
    # ------------------------------------------------------------------
    def _weighted_size(members) -> int:
        if not coarsen:
            return len(members)
        return sum(atom_weight.get(a, 1) for a in members)

    nodes: list[tuple[set[str], int, "int | None"]] = []

    def _split_recursive(members: set[str], depth: int, parent_idx: "int | None") -> int:
        node_idx = len(nodes)
        nodes.append((members, depth, parent_idx))
        if _weighted_size(members) <= max_cluster_size or depth >= 2:
            return node_idx
        try:
            parts = _cluster_subset(algorithm, nx, nx_graph, pair_weight, members, seed)
        except Exception:
            return node_idx
        if len(parts) <= 1:
            return node_idx
        for part in sorted(parts, key=lambda s: (-_weighted_size(s), sorted(s)[0])):
            _split_recursive(part, depth + 1, node_idx)
        return node_idx

    for comm in sorted(base_sets, key=lambda s: (-_weighted_size(s), sorted(s)[0])):
        _split_recursive(set(comm), 0, None)

    # Leaf nodes are the flat communities the reattach/absorb passes operate
    # on. Every leaf starts as a final set (large and small alike) so the
    # reattachment passes can see every community before absorption runs.
    children_map = _children_map(nodes)
    leaf_indices = [i for i in range(len(nodes)) if i not in children_map]
    owner_leaf: dict[int, int] = {k: leaf for k, leaf in enumerate(leaf_indices)}
    # Copy the sets — later `|=` / `.add()` must not mutate the leaf node's
    # member set in `nodes` (COM-04: the aliasing made attribution
    # order-dependent across subtrees).
    final_sets: list[set[str]] = [set(nodes[i][0]) for i in leaf_indices]
    member_of: dict[str, int] = {}
    for i, members in enumerate(final_sets):
        for eid in members:
            member_of[eid] = i

    # File/dir membership maps — shared by the stranded fallback, the
    # absorption fallbacks, and the isolate policy below. Spec-04: values
    # are atom ids (member_of keys are atom-space) — multiplicity is kept
    # per member entity so majority counting preserves entity-weighted
    # semantics exactly as pre-coarsening.
    ent_file = {
        eid: getattr(graph.entities.get(eid), "file", "") or ""
        for eid in sorted(kept_ids)
    }
    file_members: dict[str, list[str]] = {}
    dir_members: dict[str, list[str]] = {}
    for eid in sorted(ent_file):
        fpath = ent_file[eid]
        if fpath:
            keyed = atom_of.get(eid, eid) if coarsen else eid
            file_members.setdefault(fpath, []).append(keyed)
            dir_members.setdefault(fpath.rsplit("/", 1)[0], []).append(keyed)

    def _attach_to_majority(
        candidates: list[str], self_idx: int | None = None
    ) -> int | None:
        counts: dict[int, int] = {}
        for cid in candidates:
            idx = member_of.get(cid)
            if idx is None or (self_idx is not None and idx == self_idx):
                continue
            counts[idx] = counts.get(idx, 0) + 1
        if not counts:
            return None
        return max(counts.items(), key=lambda kv: (kv[1], -kv[0]))[0]

    # §2c reattachment — superhubs first (sorted), then stranded nodes; both
    # join the community of their maximum-shared-weight neighbor. Hubs are
    # all placed before stranded nodes start, so a stranded node whose only
    # neighbor is a hub always finds it in member_of (the stranding fix).
    def _reattach_by_weight(eid: str) -> bool:
        best_idx, best_w, best_nbr = -1, 0.0, ""
        for nbr in sorted(adjacency.get(eid, {})):
            w = adjacency[eid][nbr]
            idx = member_of.get(nbr)
            if idx is None or w <= 0.0:
                continue
            if (
                best_idx < 0
                or w > best_w
                or (w == best_w and nbr < best_nbr)
            ):
                best_w, best_idx, best_nbr = w, idx, nbr
        if best_idx < 0:
            return False
        final_sets[best_idx].add(eid)
        member_of[eid] = best_idx
        return True

    for eid in superhubs:
        _reattach_by_weight(eid)
    for eid in stranded_ids:
        if _reattach_by_weight(eid):
            continue
        fpath = ent_file.get(eid, "")
        idx = _attach_to_majority(file_members.get(fpath, []))
        if idx is None and fpath:
            idx = _attach_to_majority(dir_members.get(fpath.rsplit("/", 1)[0], []))
        if idx is not None:
            final_sets[idx].add(eid)
            member_of[eid] = idx

    # Mixed-core residual materialization: in a graph with a clusterable
    # core, an independent superhub/star component has no placed neighbor and
    # fails file/dir affinity — the old reattachment loop returned False and
    # silently dropped every star node. Materialize any still-unplaced
    # superhub/stranded connected components as residual leaf communities so
    # every keyed atom lands in exactly one output row.
    unplaced = sorted(
        eid for eid in (superhub_set | set(stranded_ids))
        if eid not in member_of
    )
    if unplaced:
        residual_set = set(unplaced)
        seen_residual: set[str] = set()
        residual_groups: list[set[str]] = []
        for start in unplaced:
            if start in seen_residual:
                continue
            comp = {start}
            seen_residual.add(start)
            stack = [start]
            while stack:
                node = stack.pop()
                for nbr in sorted(adjacency.get(node, {})):
                    if nbr in residual_set and nbr not in seen_residual:
                        seen_residual.add(nbr)
                        comp.add(nbr)
                        stack.append(nbr)
            residual_groups.append(comp)
        for comp in residual_groups:
            new_idx = len(final_sets)
            final_sets.append(set(comp))
            nodes.append((set(comp), 0, None))
            owner_leaf[new_idx] = len(nodes) - 1
            for eid in comp:
                member_of[eid] = new_idx
        LOGGER.info(
            "community_residual_reattachment_unplaced",
            atoms=len(unplaced),
            communities=len(residual_groups),
        )

    # ------------------------------------------------------------------
    # T1.4 small-community absorption: communities below min_size absorb
    # into the active target with the highest relative edge density
    # Σw_ij / (|comm| × |target|) — leidenalg's progressive-merge rule, so
    # big communities no longer win by size alone. Fallbacks:
    # file-majority, then dir-majority. Only genuinely unattachable smalls
    # survive as flagged singletons. Smallest-first with member_of
    # maintained throughout lets chains resolve upward (small → small →
    # large).
    # ------------------------------------------------------------------
    min_size = int(config.get("min_community_entities", 3))
    small_order = sorted(
        (i for i, s in enumerate(final_sets) if _weighted_size(s) < min_size),
        key=lambda i: (_weighted_size(final_sets[i]), i),
    )
    active: set[int] = set(range(len(final_sets)))
    for si in small_order:
        if si not in active or _weighted_size(final_sets[si]) >= min_size:
            continue
        comm = final_sets[si]
        scores: dict[int, float] = {}
        for m in sorted(comm):
            for nbr in sorted(adjacency.get(m, {})):
                w = adjacency[m][nbr]
                idx = member_of.get(nbr)
                if idx is not None and idx != si and idx in active:
                    scores[idx] = scores.get(idx, 0.0) + w
        best_idx: int | None = None
        if scores:
            best_idx = max(
                scores.items(),
                key=lambda kv: (
                    kv[1] / (_weighted_size(comm) * _weighted_size(final_sets[kv[0]])),
                    -kv[0],
                ),
            )[0]
        if best_idx is None:
            best_idx = _attach_to_majority(
                [
                    cid
                    for m in sorted(comm)
                    for cid in file_members.get(ent_file.get(m, ""), [])
                ],
                self_idx=si,
            )
        if best_idx is None:
            best_idx = _attach_to_majority(
                [
                    cid
                    for m in sorted(comm)
                    for cid in dir_members.get(
                        ent_file.get(m, "").rsplit("/", 1)[0], []
                    )
                ],
                self_idx=si,
            )
        if best_idx is not None:
            final_sets[best_idx] |= comm
            active.discard(si)
            for eid in comm:
                member_of[eid] = best_idx

    # §2d isolate policy: attach each true isolate (no weighted edges at
    # all) to its containing file's majority community, else the dominant
    # community of the file's parent directory. Runs after absorption so
    # isolates never become absorption targets.
    for eid in isolate_ids:
        fpath = ent_file.get(eid, "")
        idx = _attach_to_majority(file_members.get(fpath, []))
        if idx is None and fpath:
            idx = _attach_to_majority(dir_members.get(fpath.rsplit("/", 1)[0], []))
        if idx is not None:
            final_sets[idx].add(eid)
            member_of[eid] = idx
        else:
            # Unattachable isolate — materialize its own row instead of
            # dropping the atom (coverage invariant: every input atom
            # appears in exactly one output row).
            new_idx = len(final_sets)
            final_sets.append({eid})
            nodes.append(({eid}, 0, None))
            owner_leaf[new_idx] = len(nodes) - 1
            member_of[eid] = new_idx
            active.add(new_idx)

    # Compact: absorbed-away sets produce no row (their members live in the
    # absorber); surviving sets reindex so row ids stay dense.
    surviving = sorted(active)
    remap = {old: new for new, old in enumerate(surviving)}
    final_sets = [final_sets[old] for old in surviving]
    final_owner_leaf = {new: owner_leaf[old] for new, old in enumerate(surviving)}
    member_of = {eid: remap[i] for eid, i in member_of.items() if i in remap}

    # §3 connectivity check: each final community must be internally connected
    # within the clustered subgraph (clustered members only — attachments may
    # legitimately hang off by file/dir affinity).
    disconnected = 0
    for members in final_sets:
        clustered_members = members & cluster_id_set
        if len(clustered_members) > 1 and not _is_connected(
            clustered_members, adjacency
        ):
            disconnected += 1
    if disconnected:
        LOGGER.warning(
            "community_disconnected", count=disconnected, total=len(final_sets)
        )

    # ------------------------------------------------------------------
    # Spec-04 expansion: atom ids → member entity ids. Everything upstream
    # ran in atom-space (connectivity check correctly so); everything
    # downstream consumes entity ids exactly as pre-coarsening. Members of
    # one atom share the atom's final set and leaf attribution — same-file
    # ownership fragmentation is impossible by construction. The
    # fragmentation assertion logged here is the permanent regression
    # monitor: a nonzero count means a pipeline regression, not input data.
    # ------------------------------------------------------------------
    if coarsen:
        # Shared with the residual-materialization path: expansion plus the
        # permanent fragmentation/coverage monitor (fragmented_atoms and
        # dropped_atoms both structurally zero post-fallback).
        final_sets, member_of = _expand_atom_sets(final_sets, member_of, atom_of)

    # Coverage telemetry for ALL keyed atoms (not only multi-member ones):
    # every keyed atom must appear in exactly one final community.
    expected_atoms = (
        {atom_of.get(e, e) for e in kept_ids} if coarsen else set(kept_ids)
    )
    missing_atoms = sorted(
        atom for atom in expected_atoms if atom not in member_of
    )
    if missing_atoms:
        LOGGER.warning(
            "community_coverage_missing",
            count=len(missing_atoms),
            sample=missing_atoms[:10],
        )
    else:
        LOGGER.info(
            "community_coverage_complete",
            keyed_atoms=len(expected_atoms),
            communities=len(final_sets),
        )

    # ------------------------------------------------------------------
    # Leaf attribution: eid -> leaf node idx (original leaf for clustered
    # members; owning leaf of the absorbing set for merges/attachments).
    # ------------------------------------------------------------------
    leaf_to_final = {leaf: fi for fi, leaf in final_owner_leaf.items()}
    # COM-04: attribute every tracked member through member_of — the owning
    # leaf of the *absorbing* final set — instead of per-leaf scans over the
    # (previously aliased) node member sets. A small leaf that merged into a
    # leaf under a different subtree now attributes to the absorber, not to
    # whichever node iterated last.
    leaf_of_member: dict[str, int] = {
        eid: final_owner_leaf[fi] for eid, fi in member_of.items()
    }

    return _ClusterResult(
        nodes=nodes,
        final_sets=final_sets,
        leaf_final=leaf_to_final,
        leaf_of_member=leaf_of_member,
        adjacency=adjacency,
        cluster_id_set=cluster_id_set,
    )


def _build_community(
    comm_id: int,
    member_ids: list[str],
    graph: "GraphBackend",
    adjacency: dict[str, dict[str, float]],
    *,
    level: int,
    parent_id: "int | None",
    min_size: int,
    name_override: str | None = None,
) -> Community:
    """Build one Community row (leaf, split-parent, or domain tier)."""
    member_ids = sorted(member_ids)
    member_entities = [
        graph.entities[eid] for eid in member_ids if eid in graph.entities
    ]
    is_singleton = len(member_ids) < min_size

    file_set: set[str] = set()
    for ent in member_entities:
        if ent.file:  # poisoned/None-file entities contribute no path
            file_set.add(ent.file)

    degree_map: dict[str, int] = {}
    for eid in member_ids:
        try:
            degree_map[eid] = graph.degree_by_endpoint(eid)
        except Exception:
            degree_map[eid] = len(adjacency.get(eid, {}))

    top_sorted = sorted(
        member_ids,
        key=lambda e: (-degree_map.get(e, 0), e),
    )
    top_names = [
        graph.entities[eid].name
        for eid in top_sorted[:10]
        if eid in graph.entities
    ]

    comm_name = name_override or (top_names[0] if top_names else f"Community {comm_id}")
    description = f"{len(member_entities)} entities across {len(file_set)} files. "
    description += f"Key: {', '.join(top_names[:5])}"

    return Community(
        id=comm_id,
        name=comm_name,
        entity_count=len(member_entities),
        file_count=len(file_set),
        top_entities=top_names,
        description=description,
        file_paths=sorted(file_set),
        member_entity_ids=member_ids,
        is_singleton=is_singleton,
        parent_id=parent_id,
        level=level,
    )


def _component_sizes(
    node_ids: set[str], adjacency: dict[str, dict[str, float]]
) -> list[int]:
    """Connected-component sizes over the weighted adjacency (BFS)."""
    seen: set[str] = set()
    sizes: list[int] = []
    for start in sorted(node_ids):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        size = 0
        while stack:
            node = stack.pop()
            size += 1
            for nbr in sorted(adjacency.get(node, {})):
                if nbr not in seen:
                    seen.add(nbr)
                    stack.append(nbr)
        sizes.append(size)
    return sizes


def _size_histogram(sizes: list[int]) -> dict[str, int]:
    buckets = {"1": 0, "2-3": 0, "4-10": 0, "11-100": 0, ">100": 0}
    for s in sizes:
        if s == 1:
            buckets["1"] += 1
        elif s <= 3:
            buckets["2-3"] += 1
        elif s <= 10:
            buckets["4-10"] += 1
        elif s <= 100:
            buckets["11-100"] += 1
        else:
            buckets[">100"] += 1
    return buckets


def _is_connected(
    members: set[str], adjacency: dict[str, dict[str, float]]
) -> bool:
    """True when the member set forms one component over whitelisted edges."""
    if not members:
        return False
    start = min(members)
    seen = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        for nbr in sorted(adjacency.get(node, {})):
            if nbr in members and nbr not in seen:
                seen.add(nbr)
                stack.append(nbr)
    return seen == members


def communities_to_rows(communities: list[Community]) -> list[dict[str, Any]]:
    """Convert Community objects to row dicts for IPC writing."""
    return [c.to_dict() for c in communities]
