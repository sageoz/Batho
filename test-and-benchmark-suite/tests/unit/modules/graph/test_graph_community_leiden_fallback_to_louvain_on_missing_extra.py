"""tests/unit/modules/graph/test_graph_community_leiden_fallback_to_louvain_on_missing_extra.py — behaviour-split from tests/unit/modules/graph/test_graph_community.py."""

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



def test_leiden_fallback_to_louvain_on_missing_extra(monkeypatch):
    """When graspologic-native is absent, algorithm='leiden' degrades to the
    louvain path with a warning — never crashes the build."""
    import batho.modules.graph.community as community_mod

    def _raise(edges, seed):
        raise ImportError("graspologic_native not installed")

    monkeypatch.setattr(community_mod, "_leiden_clusters", _raise)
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
    graph = _make_graph(files, rels)
    communities = detect_communities(
        graph, {"domain_grouping": False, "algorithm": "leiden"}
    )
    assert communities
    covered = {e for c in communities for e in c.member_entity_ids}
    assert covered == {"a1", "a2", "a3", "b1", "b2", "b3"}


def test_repair_disconnected_splits_components():
    """Louvain post-pass: an internally-disconnected community splits into
    its connected components (Leiden's guarantee, reproduced)."""
    from batho.modules.graph.community import _repair_disconnected

    adjacency = {
        "a1": {"a2": 3.0},
        "a2": {"a1": 3.0},
        "b1": {"b2": 3.0},
        "b2": {"b1": 3.0},
    }
    out = _repair_disconnected([{"a1", "a2", "b1", "b2"}], adjacency)
    assert sorted(map(sorted, out)) == [["a1", "a2"], ["b1", "b2"]]
    # connected input passes through untouched
    out2 = _repair_disconnected([{"a1", "a2"}], adjacency)
    assert out2 == [{"a1", "a2"}]


def test_poisoned_entities_do_not_abort_detection():
    """Per-unit isolation: pathological entities (file=None, metadata=None,
    unknown type) must not abort detection — the healthy entities still
    cluster and the poison is either quarantined out or harmlessly attached."""
    from unittest.mock import MagicMock

    class _PoisonEntity:
        def __init__(self, eid: str):
            self.id = eid
            self.name = eid
            self.file = None  # no file → ent_file "" → no attach
            self.metadata = None  # quarantine check must tolerate
            self.type = None  # unknown type → not EXTERNAL_SYMBOL

    graph = MagicMock()
    entities = {
        "a1": _SimpleEntity("a1", "x.py"),
        "a2": _SimpleEntity("a2", "x.py"),
        "b1": _SimpleEntity("b1", "y.py"),
        "b2": _SimpleEntity("b2", "y.py"),
        "p1": _PoisonEntity("p1"),
        "p2": _PoisonEntity("p2"),
    }
    graph.entities = entities
    graph.relationships = [
        _SimpleRel("a1", "a2"),
        _SimpleRel("b1", "b2"),
        _SimpleRel("p1", "p2"),  # poison pair — must not crash the pipeline
    ]
    graph._rels_by_endpoint = {}
    for rel in graph.relationships:
        graph._rels_by_endpoint.setdefault(rel.source_id, []).append(rel)
        graph._rels_by_endpoint.setdefault(rel.target_id, []).append(rel)
    graph.degree_by_endpoint = lambda eid: len(graph._rels_by_endpoint.get(eid, []))

    communities = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    members = [set(c.member_entity_ids) for c in communities]
    assert {"a1", "a2"} in members, "healthy cluster lost to poisoned entities"
    assert {"b1", "b2"} in members, "healthy cluster lost to poisoned entities"


def test_relationship_order_byte_identical():
    import json

    files = {f"pkg/{eid}.py": [eid] for eid in _GRAPH_023_EIDS}
    orders = _relationship_orders(_GRAPH_023_EDGES)
    for algorithm in ("leiden", "louvain", "greedy_modularity"):
        cfg = {
            "domain_grouping": False,
            "min_community_entities": 2,
            "algorithm": algorithm,
            "seed": 1234,
        }
        payloads = []
        for order in orders:
            graph = _make_graph(files, order)
            communities = detect_communities(graph, cfg)
            rows = [c.to_dict() for c in communities]
            payloads.append(json.dumps(rows, sort_keys=True))
        assert (
            len(set(payloads)) == 1
        ), f"{algorithm}: shuffled relationship order changed communities"


def test_equal_weight_reattachment_tie_break():
    """Equal-weight reattachment edges must choose a deterministic total
    order (neighbor id ascending), independent of relationship insertion."""
    files = {"pkg/graph.py": ["a1", "a2", "a3", "b1", "b2", "b3", "h"]}
    edges = [
        ("a1", "a2"),
        ("a2", "a3"),
        ("a3", "a1"),
        ("b1", "b2"),
        ("b2", "b3"),
        ("b3", "b1"),
        ("h", "a1"),
        ("h", "a2"),
        ("h", "a3"),
        ("h", "b1"),
        ("h", "b2"),
        ("h", "b3"),
    ]
    orders = _relationship_orders(edges)
    for algorithm in ("leiden", "louvain", "greedy_modularity"):
        cfg = {
            "domain_grouping": False,
            "min_community_entities": 2,
            "algorithm": algorithm,
            "seed": 1234,
            "superhub_degree_percentile": 50,
        }
        signatures = set()
        for order in orders:
            graph = _make_graph(files, order)
            communities = detect_communities(graph, cfg)
            signature = tuple(
                sorted(
                    (tuple(sorted(c.member_entity_ids)), c.heuristic_label)
                    for c in communities
                )
            )
            signatures.add(signature)
            hub_community = next(
                set(c.member_entity_ids)
                for c in communities
                if "h" in c.member_entity_ids
            )
            assert (
                "a1" in hub_community
            ), f"{algorithm}: equal-weight tie did not break on lowest neighbor id"
        assert (
            len(signatures) == 1
        ), f"{algorithm}: equal-weight tie depended on relationship order"


def test_mixed_core_star_component_covered():
    """An independent hub-and-spoke component beside a clusterable core must
    materialize as a residual community — every non-noise entity appears in
    exactly one live leaf row under both flat and domain-grouped detection."""
    for domain_grouping in (False, True):
        graph = _arch_graph_024_mixed_star_graph()
        communities = detect_communities(
            graph,
            {"domain_grouping": domain_grouping},
        )
        has_children = {c.parent_id for c in communities if c.parent_id is not None}
        leaves = [
            c
            for c in communities
            if c.id not in has_children and c.absorbed_into is None
        ]
        covered = [eid for c in leaves for eid in c.member_entity_ids]
        assert len(covered) == len(
            set(covered)
        ), f"domain_grouping={domain_grouping}: duplicated leaf coverage"
        assert set(covered) == set(graph.entities), (
            f"domain_grouping={domain_grouping}: dropped "
            f"{sorted(set(graph.entities) - set(covered))}"
        )
        leaf_members = [set(c.member_entity_ids) for c in leaves]
        assert {
            "h",
            "x",
            "y",
            "z",
        } in leaf_members, (
            f"domain_grouping={domain_grouping}: star component not materialized"
        )
