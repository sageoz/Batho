"""tests/unit/modules/graph/test_graph_community.py — behaviour-split from tests/unit/modules/graph/test_graph_community.py."""

from unittest.mock import MagicMock

from batho.core.schemas import RelationshipType

from batho.modules.graph.community import _sample_graph_by_files, detect_communities

class _SimpleEntity:
    def __init__(self, eid: str, file: str, name: str = ""):
        self.id = eid
        self.file = file
        self.name = name or eid

class _SimpleRel:
    def __init__(self, source_id: str, target_id: str, rel_type=None):
        self.source_id = source_id
        self.target_id = target_id
        self.type = rel_type or RelationshipType.CALLS

def _make_graph(files: dict[str, list[str]], rels: list[tuple]):
    """Build a minimal graph-like object for community tests.

    rels items are (src, tgt) or (src, tgt, RelationshipType).
    """
    graph = MagicMock()
    entities = {}
    for file_path, eids in files.items():
        for eid in eids:
            entities[eid] = _SimpleEntity(eid, file_path)
    graph.entities = entities
    graph.relationships = [_SimpleRel(*tuple(r)) for r in rels]
    graph._rels_by_endpoint = {}
    for rel in graph.relationships:
        graph._rels_by_endpoint.setdefault(rel.source_id, []).append(rel)
        graph._rels_by_endpoint.setdefault(rel.target_id, []).append(rel)
    graph.degree_by_endpoint = lambda eid: len(graph._rels_by_endpoint.get(eid, []))
    return graph

def _naive_absorb_reference(
    split_sets: list[set[str]],
    pair_weight: dict[tuple[str, str], float],
    min_size: int,
    file_of: dict[str, str],
) -> list[set[str]]:
    """Level-1 v2 absorption semantics as a naive O(S²×E) oracle: every leaf
    starts active, smallest-first relative-density absorption over ALL
    active targets (chaining upward), then file- then dir-majority
    fallback. The indexed implementation must match this exactly."""

    def shared(a: set[str], b: set[str]) -> float:
        return sum(
            w
            for (x, y), w in pair_weight.items()
            if (x in a and y in b) or (x in b and y in a)
        )

    final = [set(c) for c in split_sets]
    active = set(range(len(final)))
    member_of: dict[str, int] = {}
    for i, s in enumerate(final):
        for e in s:
            member_of[e] = i
    file_members: dict[str, list[str]] = {}
    dir_members: dict[str, list[str]] = {}
    for e, f in file_of.items():
        file_members.setdefault(f, []).append(e)
        dir_members.setdefault(f.rsplit("/", 1)[0], []).append(e)

    def majority(candidates: list[str], self_idx: int) -> int | None:
        counts: dict[int, int] = {}
        for cid in candidates:
            idx = member_of.get(cid)
            if idx is None or idx == self_idx or idx not in active:
                continue
            counts[idx] = counts.get(idx, 0) + 1
        if not counts:
            return None
        return max(counts.items(), key=lambda kv: (kv[1], -kv[0]))[0]

    order = sorted(
        (i for i in range(len(final)) if len(final[i]) < min_size),
        key=lambda i: (len(final[i]), i),
    )
    for si in order:
        if si not in active or len(final[si]) >= min_size:
            continue
        comm = final[si]
        scores: dict[int, float] = {}
        for m in comm:
            for (x, y), w in pair_weight.items():
                other = y if x == m else (x if y == m else None)
                if other is None:
                    continue
                idx = member_of.get(other)
                if idx is not None and idx != si and idx in active:
                    scores[idx] = scores.get(idx, 0.0) + w
        best: int | None = None
        if scores:
            best = max(
                scores.items(),
                key=lambda kv: (kv[1] / (len(comm) * len(final[kv[0]])), -kv[0]),
            )[0]
        if best is None:
            best = majority(
                [c for m in comm for c in file_members.get(file_of[m], [])], si
            )
        if best is None:
            best = majority(
                [
                    c
                    for m in comm
                    for c in dir_members.get(file_of[m].rsplit("/", 1)[0], [])
                ],
                si,
            )
        if best is not None:
            final[best] |= comm
            active.discard(si)
            for e in comm:
                member_of[e] = best
    return [final[i] for i in sorted(active)]

_GRAPH_023_EIDS = [f"v{i:02d}" for i in range(15)]

_GRAPH_023_EDGES = [
    ("v00", "v01"),
    ("v00", "v09"),
    ("v00", "v14"),
    ("v01", "v02"),
    ("v01", "v09"),
    ("v02", "v03"),
    ("v03", "v04"),
    ("v03", "v07"),
    ("v03", "v12"),
    ("v04", "v05"),
    ("v05", "v06"),
    ("v05", "v07"),
    ("v06", "v07"),
    ("v06", "v12"),
    ("v07", "v08"),
    ("v07", "v09"),
    ("v08", "v09"),
    ("v08", "v10"),
    ("v08", "v11"),
    ("v09", "v10"),
    ("v10", "v11"),
    ("v11", "v12"),
    ("v12", "v13"),
    ("v13", "v14"),
]

def _relationship_orders(edges: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    original = list(edges)
    reversed_order = list(reversed(edges))
    # deterministic non-trivial permutations
    interleaved = [edges[i] for i in range(1, len(edges), 2)] + [
        edges[i] for i in range(0, len(edges), 2)
    ]
    swapped = [tuple(sorted(edge, reverse=True)) for edge in edges]
    return [original, reversed_order, interleaved, swapped]

def _arch_graph_024_mixed_star_graph():
    files: dict[str, list[str]] = {
        "tri/t1.py": ["t1"],
        "tri/t2.py": ["t2"],
        "tri/t3.py": ["t3"],
        "star/h.py": ["h"],
        "star/x.py": ["x"],
        "star/y.py": ["y"],
        "star/z.py": ["z"],
    }
    rels: list[tuple] = [
        ("t1", "t2", RelationshipType.CALLS),
        ("t2", "t3", RelationshipType.CALLS),
        ("t3", "t1", RelationshipType.CALLS),
        ("h", "x", RelationshipType.CALLS),
        ("h", "y", RelationshipType.CALLS),
        ("h", "z", RelationshipType.CALLS),
    ]
    for i in range(50):
        a, b = f"p{i}a", f"p{i}b"
        files[f"pairs/p{i}a.py"] = [a]
        files[f"pairs/p{i}b.py"] = [b]
        rels.append((a, b, RelationshipType.CALLS))
    return _make_graph(files, rels)

def test_sample_graph_by_files_keeps_whole_files_under_threshold():
    """Whole-file sampling keeps files intact until the threshold is crossed."""
    files = {
        "a.py": ["a1", "a2", "a3"],
        "b.py": ["b1", "b2"],
        "c.py": ["c1"],
    }
    rels = [("a1", "b1"), ("b2", "c1")]
    graph = _make_graph(files, rels)

    kept_ids, filtered_rels = _sample_graph_by_files(graph, 5)

    # a.py (3) + b.py (2) = 5 entities exactly
    assert kept_ids == {"a1", "a2", "a3", "b1", "b2"}
    assert len(filtered_rels) == 1
    assert filtered_rels[0].source_id == "a1"
    assert filtered_rels[0].target_id == "b1"


def test_detect_communities_disabled_by_config():
    """When enabled is False, detect_communities returns an empty list."""
    graph = _make_graph({"a.py": ["a1"]}, [])
    result = detect_communities(graph, {"domain_grouping": False, "enabled": False})
    assert result == []


def test_detect_communities_skips_above_threshold():
    """Graphs with more entities than skip_threshold should not run community detection."""
    files = {f"f{i}.py": [f"e{i}"] for i in range(10)}
    graph = _make_graph(files, [])
    result = detect_communities(
        graph, {"domain_grouping": False, "skip_threshold": 5, "sample_threshold": 2}
    )
    assert result == []


def test_detect_communities_samples_between_thresholds(monkeypatch):
    """Sampling is applied when entity count is between sample and skip thresholds."""
    files = {
        "big.py": ["b1", "b2", "b3", "b4"],
        "small.py": ["s1"],
    }
    rels = [("b1", "s1")]
    graph = _make_graph(files, rels)

    called = {"sampled": False}

    def fake_sample(g, threshold):
        called["sampled"] = True
        # Return only big.py entities/rels
        kept = {"b1", "b2", "b3", "b4"}
        filtered = [
            r for r in g.relationships if r.source_id in kept and r.target_id in kept
        ]
        return kept, filtered

    monkeypatch.setattr(
        "batho.modules.graph.community._sample_graph_by_files", fake_sample
    )

    # Mock out networkx so the test does not depend on optional deps
    monkeypatch.setitem(__import__("sys").modules, "networkx", MagicMock())

    detect_communities(
        graph, {"domain_grouping": False, "skip_threshold": 10, "sample_threshold": 2}
    )
    assert called["sampled"]


def test_sampled_path_scans_relationships_once():
    """ff5104f331c0: when sampling kicks in, graph.relationships must be
    iterated exactly once — inside _sample_graph_by_files. The pre-fix code
    built a full `whitelisted` list first and then discarded it."""
    files = {f"f{i}.py": [f"e{i}a", f"e{i}b"] for i in range(3)}  # 6 entities
    rels = [("e0a", "e0b"), ("e1a", "e1b")]
    graph = _make_graph(files, rels)

    class _CountingRels(list):
        iter_count = 0

        def __iter__(self):
            self.iter_count += 1
            return super().__iter__()

    graph.relationships = _CountingRels(graph.relationships)

    detect_communities(
        graph, {"domain_grouping": False, "skip_threshold": 100, "sample_threshold": 3}
    )

    assert graph.relationships.iter_count == 1


def test_sampled_path_drops_stub_edges():
    """The sampled branch must apply the same `unresolved:` stub filter as
    the non-sampled whitelist (kept_ids &= entity_ids_all + endpoint check)."""
    files = {"a.py": ["a1", "a2", "unresolved:x"], "b.py": ["b1", "b2"]}
    rels = [("a1", "unresolved:x"), ("a1", "a2")]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "skip_threshold": 100, "sample_threshold": 3}
    )
    all_members = {e for c in communities for e in c.member_entity_ids}
    assert "unresolved:x" not in all_members
    assert all_members == {"a1", "a2"}


def test_annotation_edges_excluded_from_clustering_input():
    """RATIONALE_FOR (T5) must not shape communities — a graph linked only by
    an annotation edge produces no communities at all."""
    files = {"a.py": ["a1", "a2"], "b.py": ["b1", "b2"]}
    # a1-a2 and b1-b2 linked structurally; a1-b1 only via RATIONALE_FOR.
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("a1", "b1", RelationshipType.RATIONALE_FOR),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph,
        {"domain_grouping": False, "skip_threshold": 1000, "sample_threshold": 1000},
    )
    for comm in communities:
        members = set(comm.member_entity_ids)
        # the annotation bridge must not merge the two structural pairs
        assert not ({"a1", "a2"} & members and {"b1", "b2"} & members)


def test_annotation_only_graph_yields_no_communities():
    """RATIONALE_FOR must not shape clustering. Post-6cd12f7be244 the coverage
    invariant still materializes the isolates as singleton rows (no
    multi-member community may form from an annotation bridge)."""
    files = {"a.py": ["a1"], "b.py": ["b1"]}
    graph = _make_graph(files, [("a1", "b1", RelationshipType.RATIONALE_FOR)])
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
        },
    )
    assert communities, "coverage invariant: isolates materialize as singleton rows"
    assert all(c.is_singleton for c in communities)
    assert all(len(c.member_entity_ids) == 1 for c in communities)


def test_sample_graph_drops_annotation_edges():
    files = {"a.py": ["a1"], "b.py": ["b1"]}
    rels = [
        ("a1", "b1", RelationshipType.RATIONALE_FOR),
        ("a1", "b1", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    kept_ids, filtered = _sample_graph_by_files(graph, 10)
    assert kept_ids == {"a1", "b1"}
    assert [r.type for r in filtered] == [RelationshipType.CALLS]


def test_zero_weight_edges_excluded_from_input():
    """CONTAINS (default weight 0) must not create clustering edges: no
    multi-member community may form from a zero-weight kind. Post-6cd12f7be244
    the coverage invariant still materializes each isolate as a singleton
    row (previously the partition returned None and dropped them)."""
    files = {"a.py": ["a1"], "b.py": ["b1"]}
    graph = _make_graph(files, [("a1", "b1", RelationshipType.CONTAINS)])
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
        },
    )
    assert communities, "coverage invariant: isolates materialize as singleton rows"
    assert all(len(c.member_entity_ids) == 1 and c.is_singleton for c in communities)


def test_weight_override_excludes_kind():
    """Config edge_weights can zero out an otherwise-structural kind: no
    clustering structure forms. Post-6cd12f7be244 the coverage invariant
    still materializes the isolates as singleton rows."""
    files = {"a.py": ["a1"], "b.py": ["b1"]}
    graph = _make_graph(files, [("a1", "b1", RelationshipType.CALLS)])
    cfg = {"edge_weights": {"CALLS": 0.0}, "domain_grouping": False}
    communities = detect_communities(graph, cfg)
    assert communities, "coverage invariant: isolates materialize as singleton rows"
    assert all(len(c.member_entity_ids) == 1 and c.is_singleton for c in communities)


def test_isolate_attached_to_file_community():
    """A degree-0 entity joins its containing file's majority community."""
    files = {"x.py": ["a1", "a2", "i1"], "y.py": ["b1", "b2"]}
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert any("i1" in m for m in members)
    # i1 attaches to the community that owns the rest of x.py
    assert any({"a1", "a2", "i1"} <= m for m in members)


def test_unattached_isolate_materializes_as_singleton():
    """An isolate in a file with no clustered members can no longer vanish:
    6cd12f7be244's coverage invariant materializes it as its own singleton
    row when file/dir majority attachment fails (previously it was silently
    dropped from every community)."""
    files = {"x.py": ["a1", "a2"], "solo.py": ["i9"]}
    graph = _make_graph(files, [("a1", "a2", RelationshipType.CALLS)])
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    rows = {tuple(sorted(c.member_entity_ids)): c for c in communities}
    assert ("i9",) in rows
    assert rows[("i9",)].is_singleton
    assert {e for c in communities for e in c.member_entity_ids} == {"a1", "a2", "i9"}


def test_superhub_dropped_and_reattached():
    """P50 cutoff drops the 4-degree hub before detection; it reattaches to
    the neighbor with max shared weight without merging the two clusters."""
    files = {"x.py": ["a1", "a2"], "y.py": ["b1", "b2"], "hub.py": ["hub"]}
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("hub", "a1", RelationshipType.CALLS),
        ("hub", "a2", RelationshipType.CALLS),
        ("hub", "b1", RelationshipType.CALLS),
        ("hub", "b2", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "min_community_entities": 2,
            "superhub_degree_percentile": 50,
        },
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert len(members) == 2
    # hub reattaches to exactly one side — stronger shared weight wins
    assert sum("hub" in m for m in members) == 1


def test_small_community_merges_into_strongest_neighbor():
    files = {"x.py": ["a1", "a2"], "y.py": ["b1", "b2", "b3"]}
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("b2", "b3", RelationshipType.CALLS),
        ("a1", "b1", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 3}
    )
    merged = [set(c.member_entity_ids) for c in communities]
    # the 2-node community merges into the 3-node one via a1-b1
    assert len(merged) == 1
    assert merged[0] == {"a1", "a2", "b1", "b2", "b3"}


def test_unmergeable_small_community_flagged_singleton():
    files = {"x.py": ["a1", "a2"], "y.py": ["b1", "b2", "b3"]}
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("b2", "b3", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 3}
    )
    singletons = [c for c in communities if c.is_singleton]
    assert len(singletons) == 1
    assert set(singletons[0].member_entity_ids) == {"a1", "a2"}


def test_absorb_matches_naive_relative_density_reference(monkeypatch):
    """The indexed absorption must produce identical communities to the
    naive relative-density oracle, including smallest-first ordering,
    small→small chaining, and the file/dir fallback chain."""
    import networkx as nx

    files = {
        "x.py": ["x1", "x2", "x3"],
        "y.py": ["y1", "y2", "y3"],
        "p.py": ["p1", "p2"],
        "q.py": ["q1"],
        "r.py": ["r1", "r2"],
    }
    rels = [
        ("x1", "x2", RelationshipType.CALLS),
        ("x2", "x3", RelationshipType.CALLS),
        ("y1", "y2", RelationshipType.CALLS),
        ("y2", "y3", RelationshipType.CALLS),
        ("p1", "p2", RelationshipType.CALLS),
        ("p1", "x1", RelationshipType.CALLS),  # P→X weight 3
        ("p1", "y1", RelationshipType.READS),  # P→Y weight 1 → P merges into X
        ("q1", "r1", RelationshipType.CALLS),  # q only links to small r
        ("r1", "r2", RelationshipType.CALLS),
        ("r1", "y2", RelationshipType.READS),  # R→Y weight 1 → R merges into Y
    ]
    graph = _make_graph(files, rels)

    partition = [
        {"x1", "x2", "x3"},
        {"y1", "y2", "y3"},
        {"p1", "p2"},
        {"q1"},
        {"r1", "r2"},
    ]
    monkeypatch.setattr(
        nx.community,
        "greedy_modularity_communities",
        lambda g, weight=None: partition,
    )

    cfg = {
        "algorithm": "greedy_modularity",
        "min_community_entities": 3,
        "superhub_degree_percentile": 100,
        "domain_grouping": False,
    }
    communities = detect_communities(graph, cfg)

    # Rebuild pair_weight exactly as detect_communities does (default weights,
    # confidence 1.0) and run the oracle over the same partition.
    weights = {
        "CALLS": 3.0,
        "READS": 1.0,
        "WRITES": 1.0,
        "IMPORTS": 2.0,
        "INHERITS": 3.0,
        "IMPLEMENTS": 3.0,
        "CONTAINS": 0.0,
    }
    pair_weight: dict[tuple[str, str], float] = {}
    for rel in graph.relationships:
        kind_w = weights.get(rel.type.name, 0.0)
        if kind_w <= 0 or rel.source_id == rel.target_id:
            continue
        key = (rel.source_id, rel.target_id)
        if key[0] > key[1]:
            key = (key[1], key[0])
        pair_weight[key] = pair_weight.get(key, 0.0) + kind_w
    file_of = {eid: f for f, eids in files.items() for eid in eids}
    expected = _naive_absorb_reference(partition, pair_weight, 3, file_of)

    got = sorted(frozenset(c.member_entity_ids) for c in communities)
    want = sorted(frozenset(s) for s in expected)
    assert got == want
    # q1's only neighbor r1 sits in the small {r1, r2} leaf — under the v2
    # semantics q1 (size 1, processed first) absorbs into r's leaf via
    # relative density (3 / (1×2)), chaining r's leaf up to min_size.
    singles = [c for c in communities if c.is_singleton]
    assert singles == []


def test_merge_pass_scales_with_edges_not_pairs():
    """Perf smoke for bed09fd99815: many small communities × many targets
    must complete promptly. The pre-fix scan was O(S × F × E); at this size
    that is ~10⁸ membership ops — the indexed pass is O(Σ degree)."""
    import time

    files: dict[str, list[str]] = {}
    rels: list[tuple] = []
    # 40 K5 cliques as merge targets
    for i in range(40):
        ids = [f"g{i}_{j}" for j in range(5)]
        files[f"big{i}.py"] = ids
        rels += [
            (ids[j], ids[k], RelationshipType.CALLS)
            for j in range(5)
            for k in range(j + 1, 5)
        ]
    # 300 small pairs, each weakly linked to one clique
    for i in range(300):
        a, b = f"s{i}a", f"s{i}b"
        files[f"small{i}.py"] = [a, b]
        rels.append((a, b, RelationshipType.CALLS))
        rels.append((a, f"g{i % 40}_0", RelationshipType.CALLS))

    graph = _make_graph(files, rels)
    start = time.monotonic()
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 3}
    )
    elapsed = time.monotonic() - start
    assert communities
    assert elapsed < 20.0
