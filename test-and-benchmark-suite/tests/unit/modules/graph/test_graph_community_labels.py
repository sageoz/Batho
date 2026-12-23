"""T4: deterministic community labeling — 5-tier fallback chain + dedup."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from batho.modules.graph.community import Community
from batho.modules.graph.community_labels import (
    _clean_name,
    build_community_card,
    card_input_hash,
    display_path,
    label_communities,
)


class _Ent:
    def __init__(self, eid: str, name: str, file: str = ""):
        self.id = eid
        self.name = name
        self.file = file


def _comm(cid: int, eids: list[str], files: list[str]) -> Community:
    return Community(
        id=cid,
        name="",
        entity_count=len(eids),
        file_count=len(files),
        file_paths=files,
        member_entity_ids=eids,
    )


def _label(comms, entities, degrees=None, blocklist=None):
    label_communities(
        comms,
        entities,
        degrees or (lambda eid: 0),
        (
            blocklist
            if blocklist is not None
            else {
                "src",
                "lib",
                "app",
                "core",
                "utils",
                "common",
                "shared",
                "helpers",
                "test",
                "tests",
            }
        ),
    )
    return [c.heuristic_label for c in comms]


def test_tier1_dominant_directory_skips_generic_segments():
    entities = {e: _Ent(e, e) for e in ["a", "b", "c"]}
    comms = [
        _comm(
            0,
            ["a", "b", "c"],
            [
                "backend/app/services/auth.py",
                "backend/app/services/graph.py",
                "backend/app/services/api.py",
            ],
        )
    ]
    labels = _label(comms, entities)
    # `app` is blocklisted; backend + services survive → "Backend Services"
    assert labels == ["Backend Services"]


def test_tier1_all_generic_dirs_falls_through():
    entities = {
        "a": _Ent("a", "graph_service"),
        "b": _Ent("b", "graph_client"),
        "c": _Ent("c", "graph_store"),
    }
    comms = [_comm(0, ["a", "b", "c"], ["src/x.py", "src/y.py", "src/z.py"])]
    labels = _label(comms, entities)
    # `src` blocklisted → tier 2 c-TF-IDF picks the dominant token `graph`
    assert "Graph" in labels[0]


def test_tier2_ctfidf_prefers_cluster_specific_tokens():
    entities = {}
    comms = []
    # Cluster 0: all names carry `auth`; cluster 1: all carry `billing`.
    for i, (tag, names) in enumerate(
        [
            ("auth", ["auth_login", "auth_logout", "auth_refresh"]),
            ("billing", ["billing_charge", "billing_refund", "billing_plan"]),
        ]
    ):
        eids = [f"{tag}{j}" for j in range(len(names))]
        for eid, name in zip(eids, names):
            entities[eid] = _Ent(eid, name)
        comms.append(_comm(i, eids, [f"{tag}/m.py"]))
    labels = _label(comms, entities)
    assert labels[0] != labels[1]
    assert "Auth" in labels[0] and "Billing" in labels[1]


def test_tier3_longest_common_prefix():
    entities = {
        "a": _Ent("a", "storefront_get"),
        "b": _Ent("b", "storefront_set"),
        "c": _Ent("c", "storefront_del"),
    }
    comms = [_comm(0, ["a", "b", "c"], [])]
    # no files → tier1 None; single cluster → c-TF-IDF df=1 idf=0... falls to
    # tier3 common prefix `storefront` (>=4 chars)
    labels = _label(comms, entities)
    assert "Storefront" in labels[0]


def test_tier4_hub_name_when_no_structure():
    entities = {
        "a": _Ent("a", "x"),
        "b": _Ent("b", "y"),
    }
    comms = [_comm(0, ["a", "b"], [])]
    # single-char names yield no >=4 affix and weak c-TF-IDF; hub naming wins.
    labels = _label(comms, entities, degrees=lambda eid: {"a": 5, "b": 1}[eid])
    assert labels[0] == "x"


def test_tier5_fallback_for_empty_community():
    comms = [_comm(0, [], [])]
    labels = _label(comms, {})
    assert labels[0] == "Community_0"


def test_label_dedup_suffix():
    entities = {
        "a": _Ent("a", "worker_a"),
        "b": _Ent("b", "worker_b"),
    }
    comms = [
        _comm(0, ["a"], ["root/jobs/a.py"]),
        _comm(1, ["b"], ["root/jobs/b.py"]),
    ]
    labels = _label(comms, entities)
    assert labels[0] != labels[1]
    assert labels[1].endswith("(2)")


def test_hash_suffix_stripped_from_labels():
    entities = {
        "a": _Ent("a", "get_entity_[800748]"),
        "b": _Ent("b", "set_entity_[ab12cd]"),
    }
    comms = [_comm(0, ["a", "b"], [])]
    labels = _label(comms, entities)
    assert "[" not in labels[0] and "]" not in labels[0]


def test_clean_name_matches_emitter_hash_pattern():
    """d7eeb16f561c: the suffix regex must match the emitter's
    `_[a-fA-F0-9]+` (scope_manager._PARAM_HASH_PATTERN) — any length,
    mixed case — not just >=4 lowercase hex."""
    assert _clean_name("get_entity_[80AB]") == "get_entity"
    assert _clean_name("get_entity_[12345]") == "get_entity"
    assert _clean_name("get_entity_[800748]") == "get_entity"
    assert _clean_name("fn_[a]") == "fn"
    assert _clean_name("fn_<Ab12Cd>") == "fn"
    # Non-hex bracket suffixes are not param hashes and must survive.
    assert _clean_name("name_[xyz]") == "name_[xyz]"
    assert _clean_name("plain_name") == "plain_name"


def test_hash_suffix_stripped_short_and_mixed_case_labels():
    """Short/uppercase suffixes (`_[80AB]`, `_[12345]`) must not leak into
    labels — they previously survived the >=4-lowercase-only pattern."""
    entities = {
        "a": _Ent("a", "get_entity_[80AB]"),
        "b": _Ent("b", "set_entity_[12345]"),
    }
    comms = [_comm(0, ["a", "b"], [])]
    labels = _label(comms, entities)
    assert "[" not in labels[0] and "]" not in labels[0]
    assert "80AB" not in labels[0] and "12345" not in labels[0]


def test_labels_deterministic_snapshot():
    entities = {e: _Ent(e, f"svc_{e}") for e in ["a", "b", "c", "d"]}
    files = ["root/services/a.py", "root/services/b.py"]
    c1 = [_comm(0, ["a", "b"], files), _comm(1, ["c", "d"], files)]
    c2 = [_comm(0, ["a", "b"], files), _comm(1, ["c", "d"], files)]
    assert _label(c1, entities) == _label(c2, entities)


def test_degenerate_separator_affix_falls_through():
    """COM-06: a common affix made entirely of separators (e.g. '____')
    strips to '' — must fall through to the next tier rather than return
    an empty label that short-circuits the fallback chain."""
    from batho.modules.graph.community_labels import _common_affix

    # common prefix '____' (4 separators) — strips to "" → must not return ""
    assert _common_affix(["____x", "____y"]) != ""
    # …and a real common affix still labels
    assert _common_affix(["storefront_get", "storefront_set"]) == "Storefront"


def test_degenerate_separator_affix_labels_via_fallback():
    """End-to-end through label_communities: all-separator affix must not
    produce an empty heuristic_label (hub naming tier picks up)."""
    entities = {
        "a": _Ent("a", "____first"),
        "b": _Ent("b", "____second"),
    }
    comms = [_comm(0, ["a", "b"], [])]
    labels = _label(comms, entities, degrees=lambda eid: {"a": 9, "b": 1}[eid])
    assert labels[0] != ""
    # 'first'/'second' share no c-TF-IDF term → hub-name fallback names
    # the community after the highest-degree member.
    assert "first" in labels[0].lower() or labels[0].startswith("Community")


# ----------------------------------------------------------------------
# 74b331ff58a9: card machine-independence — root-strip before truncation
# ----------------------------------------------------------------------


def _stub_graph():
    g = MagicMock()
    g.entities = {}
    g.relationships = []
    g.degree_by_endpoint = lambda eid: 0
    return g


def _card_row(root: str) -> dict:
    """Same community under different checkout roots — absolute
    file_paths, including the shallow dir (`<root>/batho/core`, 2
    repo-relative segments) that leaked the checkout name pre-fix."""
    return {
        "community_id": 0,
        "level": 0,
        "entity_count": 3,
        "file_count": 3,
        "file_paths": [
            f"{root}/batho/core/a.py",
            f"{root}/batho/core/b.py",
            f"{root}/batho/modules/graph/c.py",
        ],
        "member_entity_ids": ["e1", "e2", "e3"],
        "heuristic_label": "Core",
    }


class TestCardMachineIndependence:
    def test_card_and_hash_byte_identical_across_checkout_roots(self, monkeypatch):
        from batho.core.config import loader

        cards, hashes = [], []
        for root in ("/Users/alice/batho-v1.1.0", "/home/ci/work/batho"):
            monkeypatch.setattr(loader, "get_active_root", lambda root=root: Path(root))
            card = build_community_card(_card_row(root), _stub_graph())
            cards.append(card)
            hashes.append(card_input_hash(card))
        assert cards[0] == cards[1], f"cards diverge across roots: {cards}"
        assert hashes[0] == hashes[1], "card_input_hash must be root-independent"
        assert cards[0]["dominant_dirs"] == [
            "batho/core",  # shallow dir — pre-fix kept the checkout name
            "batho/modules/graph",
        ]
        blob = json.dumps(cards[0])
        assert "batho-v1.1.0" not in blob and "/Users" not in blob

    def test_display_path_normalization(self, monkeypatch):
        from batho.core.config import loader

        monkeypatch.setattr(
            loader, "get_active_root", lambda: Path("/Users/alice/repo")
        )
        # absolute under root → relative, then tail-truncated
        assert display_path("/Users/alice/repo/batho/core") == "batho/core"
        assert display_path("/Users/alice/repo/a/b/c/d.py") == "b/c/d.py"
        # outside root → graceful fallback: keep form, tail-truncate only
        assert display_path("/var/external/libs/x.py") == "external/libs/x.py"
        # already-relative → unchanged (up to tail truncation)
        assert display_path("src/auth.py") == "src/auth.py"
        assert display_path("") == ""


# ----------------------------------------------------------------------
# ARCH-GRAPH-020: root-normalize heuristic label inputs (labels, cards,
# card hashes, bundle hashes must be checkout-independent)
# ----------------------------------------------------------------------


class _DetEntity:
    def __init__(self, eid: str, name: str, file: str):
        from batho.core.schemas import EntityType

        self.id = eid
        self.name = name
        self.file = file
        self.type = EntityType.FUNCTION
        self.metadata = {}
        self.signature = None


class _DetRel:
    def __init__(self, source_id: str, target_id: str):
        from batho.core.schemas import RelationshipType

        self.source_id = source_id
        self.target_id = target_id
        self.type = RelationshipType.CALLS
        self.confidence = 1.0


class _DetGraph:
    def __init__(
        self, files_by_eid: dict[str, list[str]], edges: list[tuple[str, str]]
    ):
        self.entities = {
            eid: _DetEntity(eid, eid, path)
            for path, eids in files_by_eid.items()
            for eid in eids
        }
        self.relationships = [_DetRel(s, t) for s, t in edges]
        degrees: dict[str, int] = {}
        for rel in self.relationships:
            degrees[rel.source_id] = degrees.get(rel.source_id, 0) + 1
            degrees[rel.target_id] = degrees.get(rel.target_id, 0) + 1
        self._degrees = degrees

    def degree_by_endpoint(self, eid: str) -> int:
        return self._degrees.get(eid, 0)


def _root_graph(root: Path) -> _DetGraph:
    """Same repo-relative layout under any checkout prefix: root-level files,
    a one-level directory, and a live-shaped `batho/core` path."""
    layout = {
        "core_entry.py": ["root_alpha", "root_beta"],
        "billing/charge.py": ["charge_start", "charge_audit", "charge_cancel"],
        "batho/core/engine.py": ["engine_start", "engine_stop", "engine_run"],
    }
    files_by_eid: dict[str, list[str]] = {}
    edges: list[tuple[str, str]] = []
    for rel, eids in layout.items():
        files_by_eid[str(root / rel)] = list(eids)
        for a, b in zip(eids, eids[1:]):
            edges.append((a, b))
    return _DetGraph(files_by_eid, edges)


def test_labels_cards_and_hashes_root_independent(tmp_path, monkeypatch):
    from batho.core.config import loader
    from batho.modules.graph.community import communities_to_rows, detect_communities
    from batho.modules.graph.community_decisions import compute_bundle_hash

    roots = [
        tmp_path / "Alice Repo",
        tmp_path / "opt" / "checkout" / "repo",
    ]
    fingerprints = []
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(loader, "get_active_root", lambda root=root: root)
        graph = _root_graph(root)
        communities = detect_communities(
            graph, {"domain_grouping": False, "min_community_entities": 2}
        )
        rows = sorted(
            communities_to_rows(communities),
            key=lambda r: r["community_id"],
        )
        cards = [build_community_card(row, graph) for row in rows]
        fingerprints.append(
            (
                [r["heuristic_label"] for r in rows],
                cards,
                [card_input_hash(c) for c in cards],
                compute_bundle_hash(rows, graph),
            )
        )

    labels = [fp[0] for fp in fingerprints]
    cards = [fp[1] for fp in fingerprints]
    hashes = [fp[2] for fp in fingerprints]
    bundle_hashes = [fp[3] for fp in fingerprints]
    assert labels[0] == labels[1], f"heuristic labels leak checkout paths: {labels}"
    assert cards[0] == cards[1], "community cards differ across checkout roots"
    assert hashes[0] == hashes[1], "card_input_hash differs across checkout roots"
    assert (
        bundle_hashes[0] == bundle_hashes[1]
    ), "bundle hash differs across checkout roots"
    blob = json.dumps({"labels": labels[0], "cards": cards[0]})
    for leaked in ("Alice", "checkout", "Sageoz", "batho-wt"):
        assert (
            leaked not in blob
        ), f"checkout segment {leaked!r} leaked into labels/cards"


def test_outside_root_paths_degrade_to_name_tier(monkeypatch):
    from batho.core.config import loader

    monkeypatch.setattr(loader, "get_active_root", lambda: Path("/srv/repo"))
    entities = {
        "a": _Ent("a", "widget_parse"),
        "b": _Ent("b", "widget_render"),
    }
    comm = _comm(
        0,
        ["a", "b"],
        [
            "/mnt/alice/Checkout/widget/parse.py",
            "/mnt/alice/Checkout/widget/render.py",
        ],
    )
    labels = _label([comm], entities)
    assert labels == [
        "Widget"
    ], f"outside-root path should degrade to name labeling, got {labels}"
    assert "Alice" not in labels[0] and "Checkout" not in labels[0]


def test_display_path_without_active_root_degrades(monkeypatch):
    from batho.core.config import loader
    from batho.core.config.loader import ConfigRootNotSetError

    def _raise():
        raise ConfigRootNotSetError("no active root")

    monkeypatch.setattr(loader, "get_active_root", _raise)
    assert display_path("src/auth.py") == "src/auth.py"
    # absolute path without root context: keep tail, never crash
    assert display_path("/opt/checkout/src/auth.py") == "checkout/src/auth.py"
