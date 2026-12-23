"""Tests for ownership-atom construction (spec-04 Phase A primitive)."""

from unittest.mock import MagicMock

from batho.core.schemas import EntityType, RelationshipType
from batho.modules.graph.community import _atom_member_weights, _build_ownership_atoms


class _Ent:
    def __init__(self, eid, etype, file="f.py"):
        self.id = eid
        self.type = etype
        self.file = file


class _Rel:
    def __init__(self, source_id, target_id, rel_type):
        self.source_id = source_id
        self.target_id = target_id
        self.type = rel_type


def _entities(*specs):
    return {eid: _Ent(eid, etype) for eid, etype in specs}


def _contains(*pairs):
    return [_Rel(src, tgt, RelationshipType.CONTAINS) for src, tgt in pairs]


def test_class_methods_collapse_to_class_root():
    ents = _entities(
        ("C", EntityType.CLASS), ("m1", EntityType.METHOD), ("m2", EntityType.METHOD)
    )
    rels = _contains(("C", "m1"), ("C", "m2"))
    atoms = _build_ownership_atoms({"C", "m1", "m2"}, ents, rels)
    assert atoms == {"C": "C", "m1": "C", "m2": "C"}


def test_nested_classes_fold_into_outermost():
    ents = _entities(
        ("Outer", EntityType.CLASS),
        ("Inner", EntityType.CLASS),
        ("m", EntityType.METHOD),
    )
    rels = _contains(("Outer", "Inner"), ("Inner", "m"))
    atoms = _build_ownership_atoms({"Outer", "Inner", "m"}, ents, rels)
    assert atoms == {"Outer": "Outer", "Inner": "Outer", "m": "Outer"}


def test_module_level_functions_are_singleton_atoms():
    ents = _entities(("f", EntityType.FUNCTION), ("g", EntityType.FUNCTION))
    atoms = _build_ownership_atoms({"f", "g"}, ents, [])
    assert atoms == {"f": "f", "g": "g"}


def test_function_closures_staple_to_function():
    ents = _entities(("f", EntityType.FUNCTION), ("clo", EntityType.FUNCTION))
    rels = _contains(("f", "clo"))
    atoms = _build_ownership_atoms({"f", "clo"}, ents, rels)
    assert atoms == {"f": "f", "clo": "f"}


def test_module_root_never_staples():
    """MODULE ownership would glue whole files — excluded by design."""
    ents = _entities(
        ("mod", EntityType.MODULE),
        ("f1", EntityType.FUNCTION),
        ("f2", EntityType.FUNCTION),
    )
    rels = _contains(("mod", "f1"), ("mod", "f2"))
    atoms = _build_ownership_atoms({"mod", "f1", "f2"}, ents, rels)
    assert atoms["f1"] == "f1"
    assert atoms["f2"] == "f2"
    assert atoms["mod"] == "mod"


def test_module_wrapper_does_not_block_class_atoms():
    """A module containing a class: the class still staples its methods."""
    ents = _entities(
        ("mod", EntityType.MODULE),
        ("C", EntityType.CLASS),
        ("m", EntityType.METHOD),
    )
    rels = _contains(("mod", "C"), ("C", "m"))
    atoms = _build_ownership_atoms({"mod", "C", "m"}, ents, rels)
    assert atoms["C"] == "C"
    assert atoms["m"] == "C"
    assert atoms["mod"] == "mod"


def test_markup_trees_never_staple():
    ents = _entities(
        ("doc", EntityType.DOCUMENT),
        ("sec", EntityType.SECTION),
        ("s", EntityType.SETTING),
    )
    rels = _contains(("doc", "sec"), ("sec", "s"))
    atoms = _build_ownership_atoms({"doc", "sec", "s"}, ents, rels)
    assert atoms == {"doc": "doc", "sec": "sec", "s": "s"}


def test_struct_enum_trait_interface_owners():
    for owner in (
        EntityType.STRUCT,
        EntityType.ENUM,
        EntityType.TRAIT,
        EntityType.INTERFACE,
    ):
        ents = _entities(("T", owner), ("m", EntityType.METHOD))
        rels = _contains(("T", "m"))
        atoms = _build_ownership_atoms({"T", "m"}, ents, rels)
        assert atoms["m"] == "T", owner


def test_entities_outside_kept_set_break_chains():
    """A quarantined/excluded parent means the child stands alone (DD3)."""
    ents = _entities(("C", EntityType.CLASS), ("m", EntityType.METHOD))
    rels = _contains(("C", "m"))
    atoms = _build_ownership_atoms({"m"}, ents, rels)  # C not kept
    assert atoms == {"m": "m"}


def test_non_contains_relations_ignored():
    ents = _entities(("C", EntityType.CLASS), ("m", EntityType.METHOD))
    rels = [_Rel("C", "m", RelationshipType.CALLS)]
    atoms = _build_ownership_atoms({"C", "m"}, ents, rels)
    assert atoms == {"C": "C", "m": "m"}


def test_conflicting_parents_deterministic():
    """Defensive: byte-nesting can't produce two parents, but resolution
    must be deterministic if input lies."""
    ents = _entities(
        ("A", EntityType.CLASS), ("B", EntityType.CLASS), ("m", EntityType.METHOD)
    )
    rels = _contains(("B", "m"), ("A", "m"))
    a1 = _build_ownership_atoms({"A", "B", "m"}, ents, rels)
    a2 = _build_ownership_atoms({"A", "B", "m"}, ents, list(reversed(rels)))
    assert a1 == a2
    assert a1["m"] == "A"  # lexicographically smallest parent wins


def test_cycle_never_hangs():
    ents = _entities(("a", EntityType.CLASS), ("b", EntityType.CLASS))
    rels = _contains(("a", "b"), ("b", "a"))
    atoms = _build_ownership_atoms({"a", "b"}, ents, rels)  # must terminate
    assert set(atoms) == {"a", "b"}


def test_member_weights():
    atoms = {"C": "C", "m1": "C", "m2": "C", "f": "f"}
    weights = _atom_member_weights(atoms)
    assert weights == {"C": 3, "f": 1}


# ------------------------------------------------------------------
# Behavioral contract tests (spec C2/C3) — typed end-to-end detection.
# ------------------------------------------------------------------

from batho.modules.graph.community import detect_communities


class _TypedEntity:
    def __init__(self, eid, etype, file):
        self.id = eid
        self.type = etype
        self.file = file
        self.name = eid


def _typed_graph(files, rels):
    """files: {path: [(eid, EntityType)]}; rels: [(src, tgt, type)] (dupes = multiplicity)."""
    graph = MagicMock()
    entities = {}
    for fpath, entries in files.items():
        for eid, etype in entries:
            entities[eid] = _TypedEntity(eid, etype, fpath)
    graph.entities = entities
    graph.relationships = [_Rel(s, t, rt) for s, t, rt in rels]
    graph._rels_by_endpoint = {}
    for rel in graph.relationships:
        graph._rels_by_endpoint.setdefault(rel.source_id, []).append(rel)
        graph._rels_by_endpoint.setdefault(rel.target_id, []).append(rel)
    graph.degree_by_endpoint = lambda eid: len(graph._rels_by_endpoint.get(eid, []))
    return graph


def _fragmentation_graph():
    """Class C (c.py) whose methods couple heavily to two divergent external
    clusters — the exact ArrowGraph pathology in miniature."""
    files = {
        "c.py": [
            ("C", EntityType.CLASS),
            ("m1", EntityType.METHOD),
            ("m2", EntityType.METHOD),
        ],
        "x.py": [
            ("x1", EntityType.FUNCTION),
            ("x2", EntityType.FUNCTION),
            ("x3", EntityType.FUNCTION),
        ],
        "y.py": [
            ("y1", EntityType.FUNCTION),
            ("y2", EntityType.FUNCTION),
            ("y3", EntityType.FUNCTION),
        ],
    }
    rels = [
        ("C", "m1", RelationshipType.CONTAINS),
        ("C", "m2", RelationshipType.CONTAINS),
    ]
    # X cluster tightly knit; m1 pulled hard toward it (multiplicity)
    for a, b in [("x1", "x2"), ("x2", "x3"), ("x1", "x3")]:
        rels += [(a, b, RelationshipType.CALLS)] * 6
    for t in ("x1", "x2", "x3"):
        rels += [("m1", t, RelationshipType.CALLS)] * 8
    # Y cluster tightly knit; m2 pulled hard toward it
    for a, b in [("y1", "y2"), ("y2", "y3"), ("y1", "y3")]:
        rels += [(a, b, RelationshipType.CALLS)] * 6
    for t in ("y1", "y2", "y3"):
        rels += [("m2", t, RelationshipType.CALLS)] * 8
    return _typed_graph(files, rels)


def _communities_of(communities, eid):
    return tuple(sorted(c.id for c in communities if eid in c.member_entity_ids))


def test_coarsening_makes_fragmentation_impossible():
    graph = _fragmentation_graph()
    comms = detect_communities(
        graph,
        {"domain_grouping": False, "min_community_entities": 2, "max_cluster_size": 50},
    )
    assert comms, "detection produced no communities"
    homes = {_communities_of(comms, e) for e in ("C", "m1", "m2")}
    assert len(homes) == 1, f"class torn apart: {homes}"
    home = homes.pop()
    assert home, "class members unattributed"


def test_kill_switch_restores_legacy_input_shape(monkeypatch):
    """Spec-04 acceptance criterion 1: disabling restores the legacy input
    shape. Positive proof: with the flag off the atom primitive must never be
    consulted (endpoint mapping is identity); with it on it must be."""
    import batho.modules.graph.community as community_mod

    calls = []
    real = community_mod._build_ownership_atoms

    def _spy(kept_ids, entities, rels):
        calls.append(len(kept_ids))
        return real(kept_ids, entities, rels)

    monkeypatch.setattr(community_mod, "_build_ownership_atoms", _spy)

    graph = _fragmentation_graph()
    on = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "min_community_entities": 2,
            "ownership_coarsening": True,
        },
    )
    assert on, "detection must run with coarsening on"
    assert calls, "atom primitive must run when the flag is on"
    on_homes = {_communities_of(on, e) for e in ("C", "m1", "m2")}
    assert len(on_homes) == 1

    calls.clear()
    graph = _fragmentation_graph()
    off = detect_communities(
        graph,
        {
            "domain_grouping": False,
            "min_community_entities": 2,
            "ownership_coarsening": False,
        },
    )
    assert off, "detection must run with coarsening off"
    assert not calls, "atom primitive must NOT run when the flag is off"


def test_intra_atom_self_loops_collapse_without_error():
    """Methods calling each other — intra-atom edges must vanish cleanly."""
    files = {
        "c.py": [
            ("C", EntityType.CLASS),
            ("m1", EntityType.METHOD),
            ("m2", EntityType.METHOD),
        ],
        "o.py": [
            ("o1", EntityType.FUNCTION),
            ("o2", EntityType.FUNCTION),
            ("o3", EntityType.FUNCTION),
        ],
    }
    rels = [
        ("C", "m1", RelationshipType.CONTAINS),
        ("C", "m2", RelationshipType.CONTAINS),
        ("m1", "m2", RelationshipType.CALLS),
        ("m2", "m1", RelationshipType.CALLS),
        ("m1", "o1", RelationshipType.CALLS),
        ("o1", "o2", RelationshipType.CALLS),
        ("o2", "o3", RelationshipType.CALLS),
    ]
    graph = _typed_graph(files, rels)
    comms = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    assert comms
    homes = {_communities_of(comms, e) for e in ("C", "m1", "m2")}
    assert len(homes) == 1


def test_two_classes_never_merge_into_one_atom():
    """Distinct classes stay distinct atoms — stapling is per ownership tree."""
    files = {
        "ab.py": [
            ("A", EntityType.CLASS),
            ("am", EntityType.METHOD),
            ("B", EntityType.CLASS),
            ("bm", EntityType.METHOD),
        ],
        "o.py": [
            ("o1", EntityType.FUNCTION),
            ("o2", EntityType.FUNCTION),
            ("o3", EntityType.FUNCTION),
        ],
    }
    rels = [
        ("A", "am", RelationshipType.CONTAINS),
        ("B", "bm", RelationshipType.CONTAINS),
        ("am", "o1", RelationshipType.CALLS),
        ("bm", "o1", RelationshipType.CALLS),
        ("o1", "o2", RelationshipType.CALLS),
        ("o2", "o3", RelationshipType.CALLS),
    ]
    graph = _typed_graph(files, rels)
    comms = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    assert comms
    # each class must be whole wherever it landed — never half of it anywhere
    for cls, meth in (("A", "am"), ("B", "bm")):
        chomes = _communities_of(comms, cls)
        mhomes = _communities_of(comms, meth)
        assert chomes == mhomes, f"{cls} torn from {meth}: {chomes} vs {mhomes}"


# ------------------------------------------------------------------
# Coverage invariant (6cd12f7be244 / d8636738a259): no partition input may
# vanish — isolate atoms materialize, pure stars survive the superhub cut.
# ------------------------------------------------------------------


def _self_contained_class_graph():
    """Class whose only coupling edges are intra-atom (self-loops after
    coarsening) — the exact shape that used to evaporate from coverage."""
    files = {
        "c.py": [
            ("C", EntityType.CLASS),
            ("m1", EntityType.METHOD),
            ("m2", EntityType.METHOD),
        ],
    }
    rels = [
        ("C", "m1", RelationshipType.CONTAINS),
        ("C", "m2", RelationshipType.CONTAINS),
        ("m1", "m2", RelationshipType.CALLS),
        ("m2", "m1", RelationshipType.CALLS),
    ]
    return _typed_graph(files, rels)


def test_self_contained_class_alone_in_partition_is_covered():
    """6cd12f7be244 case 1: all coupling edges collapse to intra-atom
    self-loops; the partition has nothing else clusterable. The class must
    still materialize — exactly one row, every member covered."""
    graph = _self_contained_class_graph()
    comms = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    covered = {e for c in comms for e in c.member_entity_ids}
    assert covered == {"C", "m1", "m2"}, f"class evaporated: {comms!r}"
    assert len(comms) == 1


def test_self_contained_class_alongside_unrelated_cluster_is_covered():
    """6cd12f7be244 case 2: even when the isolate-attach pass runs (another
    cluster exists), a majority-less isolate atom must materialize as its own
    row instead of being dropped."""
    files = {
        "c.py": [("C", EntityType.CLASS), ("m1", EntityType.METHOD)],
        "o.py": [("o1", EntityType.FUNCTION), ("o2", EntityType.FUNCTION)],
    }
    rels = [
        ("C", "m1", RelationshipType.CONTAINS),
        ("o1", "o2", RelationshipType.CALLS),
    ]
    graph = _typed_graph(files, rels)
    comms = detect_communities(
        graph, {"domain_grouping": False, "min_community_entities": 2}
    )
    covered = {e for c in comms for e in c.member_entity_ids}
    assert covered == {"C", "m1", "o1", "o2"}, f"class dropped: {comms!r}"
    homes = {_communities_of(comms, e) for e in ("C", "m1")}
    assert len(homes) == 1, "class must stay whole"


def _star_graph(leaves: int):
    files = {"hub.py": [("hub", EntityType.FUNCTION)]}
    files["hub.py"] += [(f"l{i}", EntityType.FUNCTION) for i in range(leaves)]
    rels = [("hub", f"l{i}", RelationshipType.CALLS) for i in range(leaves)]
    return _typed_graph(files, rels)


def test_pure_star_below_superhub_cutoff_still_clusters():
    """Baseline (d8636738a259): below the percentile cutoff the star clusters
    normally — behavior must be unchanged."""
    graph = _star_graph(99)
    comms = detect_communities(
        graph,
        {
            "domain_grouping": False,
        },
    )
    covered = {e for c in comms for e in c.member_entity_ids}
    assert len(covered) == 100
    assert comms


def test_pure_star_at_superhub_cutoff_is_covered():
    """d8636738a259: at/above the cutoff the hub is superhub-filtered and every
    leaf strands; the residual-materialization fallback must keep the whole
    component in coverage (previously: zero rows, zero covered entities)."""
    for leaves in (100, 101):
        graph = _star_graph(leaves)
        comms = detect_communities(
            graph,
            {
                "domain_grouping": False,
            },
        )
        assert comms, f"{leaves}-leaf star dropped entirely"
        covered = {e for c in comms for e in c.member_entity_ids}
        assert len(covered) == leaves + 1, f"{leaves}-leaf star lost entities"


def test_coarsening_monitor_asserts_zero_fragmentation_and_drops():
    """Spec-04 criterion 2, 'asserted, not eyeballed': the ownership_coarsening
    event must report fragmented_atoms == 0 and dropped_atoms == 0 on a
    fragmentation-shaped graph (05a95c3173ac)."""
    from structlog.testing import capture_logs

    graph = _fragmentation_graph()
    with capture_logs() as logs:
        comms = detect_communities(
            graph,
            {
                "domain_grouping": False,
                "min_community_entities": 2,
                "max_cluster_size": 50,
            },
        )
    assert comms
    events = [e for e in logs if e.get("event") == "ownership_coarsening"]
    assert events, "ownership_coarsening event not emitted"
    for e in events:
        assert e["fragmented_atoms"] == 0
        assert e["dropped_atoms"] == 0


def test_monitor_reports_zero_dropped_for_self_contained_class():
    """Pre-F1 this graph dropped its only multi-member atom; the monitor must
    now prove the fallback keeps dropped_atoms at zero."""
    from structlog.testing import capture_logs

    graph = _self_contained_class_graph()
    with capture_logs() as logs:
        detect_communities(
            graph, {"domain_grouping": False, "min_community_entities": 2}
        )
    events = [e for e in logs if e.get("event") == "ownership_coarsening"]
    assert events
    assert any(e["multi_member_atoms"] == 1 for e in events)
    for e in events:
        assert e["dropped_atoms"] == 0
