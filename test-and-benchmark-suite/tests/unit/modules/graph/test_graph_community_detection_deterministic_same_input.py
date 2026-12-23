"""tests/unit/modules/graph/test_graph_community_detection_deterministic_same_input.py — behaviour-split from tests/unit/modules/graph/test_graph_community.py."""

from unittest.mock import MagicMock

from batho.core.schemas import RelationshipType

from batho.modules.graph.community import _sample_graph_by_files, detect_communities
from tests.unit.modules.graph.test_graph_community import _arch_graph_024_mixed_star_graph
from tests.unit.modules.graph.test_graph_community import _make_graph
from tests.unit.modules.graph.test_graph_community import _naive_absorb_reference
from tests.unit.modules.graph.test_graph_community import _relationship_orders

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



def test_detection_deterministic_same_input():
    files = {
        "x.py": ["a1", "a2", "a3"],
        "y.py": ["b1", "b2", "b3"],
    }
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("a2", "a3", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("b2", "b3", RelationshipType.CALLS),
        ("a3", "b1", RelationshipType.READS),
    ]
    g1 = _make_graph(files, rels)
    g2 = _make_graph(files, rels)
    c1 = detect_communities(g1, {"domain_grouping": False, "min_community_entities": 2})
    c2 = detect_communities(g2, {"domain_grouping": False, "min_community_entities": 2})
    sig1 = [(sorted(c.member_entity_ids), c.heuristic_label) for c in c1]
    sig2 = [(sorted(c.member_entity_ids), c.heuristic_label) for c in c2]
    assert sig1 == sig2


def test_chained_superhub_follows_reattached_hub():
    """7bd9415b4301: member_of must record best_idx, not the stale loop var.

    h1 reattaches to comm A (three CALLS edges). h2's only *attached* path is
    through h1 (weighted 6 via edge multiplicity), so h2 must land in the same
    community as h1 — not wherever h1's last-iterated neighbor happens to sit.
    """
    files = {
        "a.py": ["a1", "a2", "a3"],
        "b.py": ["b1", "b2"],
        "x.py": ["x1", "x2"],
        "y.py": ["y1"],
        "z.py": ["z1"],
        "h1.py": ["h1"],
        "h2.py": ["h2"],
    }
    rels = [
        ("a1", "a2", RelationshipType.CALLS),
        ("a2", "a3", RelationshipType.CALLS),
        ("b1", "b2", RelationshipType.CALLS),
        ("x1", "x2", RelationshipType.CALLS),
        ("h1", "a1", RelationshipType.CALLS),
        ("h1", "a2", RelationshipType.CALLS),
        ("h1", "a3", RelationshipType.CALLS),
        ("h2", "h1", RelationshipType.CALLS),
        ("h2", "h1", RelationshipType.CALLS),  # multiplicity: weight 6 via h1
        ("h2", "x1", RelationshipType.CALLS),
        ("h2", "y1", RelationshipType.CALLS),
        ("h2", "z1", RelationshipType.CALLS),
        # h1's weakest tie is appended last so the stale loop var is idx(B)
        ("h1", "b1", RelationshipType.READS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "min_community_entities": 2,
            "superhub_degree_percentile": 73,
        },
    )
    members = [set(c.member_entity_ids) for c in communities]
    h1_comm = next(m for m in members if "h1" in m)
    assert "h2" in h1_comm  # follows its reattached hub, not a stale index
    assert {"a1", "a2", "a3", "h1", "h2"} <= h1_comm


def test_isolate_attaches_to_singleton_file_community():
    """59960875b22f: singletons are communities too — an isolate whose
    file-mates form an unmergeable singleton must join it, not drop."""
    files = {
        "s.py": ["s1", "s2", "i1"],  # i1 has no edges (isolate)
        "x.py": ["x1", "x2", "x3"],
    }
    rels = [
        ("s1", "s2", RelationshipType.CALLS),
        ("x1", "x2", RelationshipType.CALLS),
        ("x2", "x3", RelationshipType.CALLS),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 3}
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert {"s1", "s2", "i1"} in members


class TestEdgeConfidenceSemantics:
    """COM-07: an explicit confidence=0.0 edge carries zero clustering
    weight — the falsy-or default promoted it to 1.0, so a ghost bridge
    could drag an isolate into a community it doesn't belong to."""

    def _graph(self, conf):
        from batho.core.schemas import (
            Entity,
            EntityType,
            Relationship,
            RelationshipType,
        )
        from batho.modules.graph import InMemoryGraph

        g = InMemoryGraph()
        # tight trio + an isolate (different file — rules out dir-attach)
        # linked only by the conf-param edge
        ents = [
            Entity(
                type=EntityType.FUNCTION,
                name=n,
                file="b.py" if n == "ghost_link" else "a.py",
                start_line=i,
                end_line=i + 1,
            )
            for i, n in enumerate(["fa", "fb", "fc", "ghost_link"])
        ]
        for e in ents:
            g.add_entity(e)
        for a, b in ((0, 1), (1, 2), (0, 2)):
            g.add_relationship(
                Relationship(
                    source_id=ents[a].id,
                    target_id=ents[b].id,
                    type=RelationshipType.CALLS,
                    file="a.py",
                )
            )
        g.add_relationship(
            Relationship(
                source_id=ents[3].id,
                target_id=ents[0].id,
                type=RelationshipType.CALLS,
                file="b.py",
                confidence=conf,
            )
        )
        return g, ents

    def test_zero_confidence_edge_carries_no_weight(self):
        from batho.modules.graph import detect_communities

        g, ents = self._graph(conf=0.0)
        comms = detect_communities(
            g, {"domain_grouping": False, "min_community_entities": 2}
        )
        for c in comms:
            # the isolate must not ride a zero-weight edge into the trio
            if ents[3].id in c.member_entity_ids:
                assert {ents[0].id, ents[1].id, ents[2].id} - set(
                    c.member_entity_ids
                ), "zero-confidence edge attached the isolate to the trio"

    def test_full_confidence_edge_attaches_isolate(self):
        from batho.modules.graph import detect_communities

        g, ents = self._graph(conf=1.0)
        comms = detect_communities(
            g, {"domain_grouping": False, "min_community_entities": 2}
        )
        joined = any(
            ents[3].id in c.member_entity_ids
            for c in comms
            if len(c.member_entity_ids) > 1
        )
        assert joined, "full-weight edge should attach the isolate"


class TestGenericDirBlocklist:
    """COM-11: `generic_dir_blocklist: []` must mean "no blocklist" — the
    falsy-or silently restored defaults, so `src/` could never label."""

    def _graph(self):
        from batho.core.schemas import (
            Entity,
            EntityType,
            Relationship,
            RelationshipType,
        )
        from batho.modules.graph import InMemoryGraph

        g = InMemoryGraph()
        ents = [
            Entity(
                type=EntityType.FUNCTION,
                name=f"fn_{i}",
                file="src/m.py",
                start_line=i * 3,
                end_line=i * 3 + 2,
            )
            for i in range(4)
        ]
        for e in ents:
            g.add_entity(e)
        for a, b in zip(ents, ents[1:]):
            g.add_relationship(
                Relationship(
                    source_id=a.id,
                    target_id=b.id,
                    type=RelationshipType.CALLS,
                    file="src/m.py",
                )
            )
        return g

    def test_empty_blocklist_allows_src_label(self):
        from batho.modules.graph import detect_communities

        g = self._graph()
        comms = detect_communities(
            g,
            {
                "domain_grouping": False,
                "min_community_entities": 2,
                "generic_dir_blocklist": [],
            },
        )
        labels = [c.heuristic_label for c in comms]
        assert "Src" in labels

    def test_default_blocklist_still_excludes_src(self):
        from batho.modules.graph import detect_communities

        g = self._graph()
        comms = detect_communities(
            g, {"domain_grouping": False, "min_community_entities": 2}
        )
        labels = [c.heuristic_label for c in comms]
        assert "Src" not in labels


def test_stranded_pair_follows_reattached_hub():
    """Level-1 stranding fix: s1/s2 are weakly linked to each other and
    strongly to a superhub. The old order (merge before hub reattachment)
    froze the s-pair as a 2-entity singleton because the hub had no
    member_of entry yet; v2 reattaches hubs first, so the s-pair follows
    it via absorption."""
    files = {
        "a.py": ["a1", "a2", "a3"],
        "b.py": ["b1", "b2", "b3"],
        "h.py": ["hub"],
        "s.py": ["s1", "s2"],
    }
    rels = [
        ("a1", "a2"),
        ("a2", "a3"),
        ("a1", "a3"),
        ("b1", "b2"),
        ("b2", "b3"),
        ("b1", "b3"),
        ("hub", "a1"),
        ("hub", "a2"),
        ("hub", "a3"),
        ("hub", "b1"),
        ("hub", "b2"),
        ("hub", "b3"),
        ("s1", "s2"),
        ("s1", "hub"),
        ("s2", "hub"),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "superhub_degree_percentile": 80,
            "min_community_entities": 3,
        },
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert not any(len(m) == 1 for m in members), "1-entity row emitted"
    assert any(
        {"s1", "s2"} <= m and "hub" in m for m in members
    ), "stranded pair did not follow its reattached hub"


def test_small_comm_absorbs_by_file_majority():
    """A small leaf with no weighted neighbors outside itself absorbs into
    the community owning the majority of its file-mates (fallback chain
    step 2), instead of being flagged as an unmergeable singleton."""
    files = {
        "x.py": ["a1", "a2", "a3", "p1", "p2"],
        "y.py": ["b1", "b2", "b3"],
    }
    rels = [
        ("a1", "a2"),
        ("a2", "a3"),
        ("a1", "a3"),
        ("b1", "b2"),
        ("b2", "b3"),
        ("b1", "b3"),
        ("p1", "p2"),
    ]
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 3}
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert {"a1", "a2", "a3", "p1", "p2"} in members
    assert not any(c.is_singleton for c in communities)


def test_absorption_uses_relative_density_not_raw_weight(monkeypatch):
    """Relative density Σw/(|comm|×|target|) must pick the small dense
    target over the big sparse one — the old raw-shared-weight rule picked
    the big target purely for its size."""
    import networkx as nx

    big = [f"g{i}" for i in range(10)]
    files = {
        "big.py": big,
        "small.py": ["h1", "h2", "h3"],
        "s.py": ["s1", "s2"],
    }
    rels = (
        [(big[i], big[j]) for i in range(10) for j in range(i + 1, 10)]
        + [("h1", "h2"), ("h2", "h3"), ("h1", "h3")]
        + [("s1", "s2"), ("s1", "g0"), ("s2", "g0"), ("s1", "h1")]
    )
    graph = _make_graph(files, rels)
    partition = [set(big), {"h1", "h2", "h3"}, {"s1", "s2"}]
    monkeypatch.setattr(
        nx.community,
        "greedy_modularity_communities",
        lambda g, weight=None: partition,
    )
    communities = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "algorithm": "greedy_modularity",
            "min_community_entities": 3,
            "superhub_degree_percentile": 100,
        },
    )
    members = [set(c.member_entity_ids) for c in communities]
    # shared weight: big=6 (density 6/(2×10)=0.3), small=3 (density
    # 3/(2×3)=0.5) → the s-pair must land with the small target.
    assert {"h1", "h2", "h3", "s1", "s2"} in members
    assert not any({"s1", "s2"} <= m and "g0" in m for m in members)


def test_golden_byte_identical_rows():
    """AGENTS.md invariant: same input ⇒ byte-identical output — the full
    row dicts (ids, order, labels, hierarchy) must match across runs."""
    files = {
        "x.py": ["a1", "a2", "a3"],
        "y.py": ["b1", "b2", "b3"],
        "z.py": ["c1", "c2"],
    }
    rels = [
        ("a1", "a2"),
        ("a2", "a3"),
        ("a1", "a3"),
        ("b1", "b2"),
        ("b2", "b3"),
        ("b1", "b3"),
        ("c1", "c2"),
        ("a3", "b1"),
        ("c2", "a1"),
    ]
    sig1 = [c.to_dict() for c in detect_communities(_make_graph(files, rels), {})]
    sig2 = [c.to_dict() for c in detect_communities(_make_graph(files, rels), {})]
    assert sig1 == sig2


def test_all_algorithms_run():
    """Algorithm parity: leiden (graspologic-native), louvain (networkx
    core), and greedy_modularity (legacy) all partition the same fixture."""
    files = {
        "x.py": ["a1", "a2", "a3"],
        "y.py": ["b1", "b2", "b3"],
    }
    rels = [
        ("a1", "a2"),
        ("a2", "a3"),
        ("a1", "a3"),
        ("b1", "b2"),
        ("b2", "b3"),
        ("b1", "b3"),
    ]
    for algorithm in ("leiden", "louvain", "greedy_modularity"):
        graph = _make_graph(files, rels)
        communities = detect_communities(
            graph, {"domain_grouping": False, "algorithm": algorithm}
        )
        assert communities, f"{algorithm} produced no communities"
        covered = {e for c in communities for e in c.member_entity_ids}
        assert covered == {"a1", "a2", "a3", "b1", "b2", "b3"}
