"""tests/unit/modules/graph/test_graph_community_replay_duplicate_membership_target_role_disambiguates.py — behaviour-split from tests/unit/modules/graph/test_graph_community_replay.py."""

from __future__ import annotations

import copy

from batho.modules.graph.community_decisions import compute_member_digest

from batho.modules.graph.community_replay import replay_from_journal, replay_refinements
from tests.unit.modules.graph.test_graph_community_replay import _bundle_layout
from tests.unit.modules.graph.test_graph_community_replay import _entry
from tests.unit.modules.graph.test_graph_community_replay import _fake_graph
from tests.unit.modules.graph.test_graph_community_replay import _full_rows
from tests.unit.modules.graph.test_graph_community_replay import _interior_rows
from tests.unit.modules.graph.test_graph_community_replay import _label_entry
from tests.unit.modules.graph.test_graph_community_replay import _merge_entry
from tests.unit.modules.graph.test_graph_community_replay import _projection
from tests.unit.modules.graph.test_graph_community_replay import _rows
from tests.unit.modules.graph.test_graph_community_replay import _split_entry






class _E:
    def __init__(self, eid, file, name):
        self.id = eid
        self.file = file
        self.name = name
        self.type = "FUNCTION"
        self.metadata = {}

class _R:
    def __init__(self, s, t):
        self.source_id = s
        self.target_id = t
        self.type = "CALLS"
        self.confidence = 1.0



_EQ_FIELDS = (
    "name",
    "heuristic_label",
    "level",
    "entity_count",
    "file_count",
    "file_paths",
    "member_entity_ids",
    "is_singleton",
    "top_entities",
    "description",
    "llm_label",
    "label_input_hash",
)




def test_duplicate_membership_target_role_disambiguates(
    monkeypatch,
):
    from pathlib import Path

    from batho.core.config import loader

    monkeypatch.setattr(
        loader, "get_active_root", lambda: Path("/tmp/batho-replay-test")
    )

    def make_rows():
        return [
            {
                "community_id": 10,
                "name": "root",
                "parent_id": None,
                "level": 0,
                "member_entity_ids": ["a", "b"],
                "entity_count": 2,
                "absorbed_into": None,
                "heuristic_label": "root",
            },
            {
                "community_id": 11,
                "name": "child",
                "parent_id": 10,
                "level": 1,
                "member_entity_ids": ["a", "b"],
                "entity_count": 2,
                "absorbed_into": None,
                "heuristic_label": "child",
            },
        ]

    parent_rows = make_rows()
    parent_entry = _label_entry(["a", "b"], "Parent Label")
    parent_entry["payload"]["target_role"] = "interior"
    parent_entry["payload"]["target_level"] = 0
    replay_refinements(parent_rows, [parent_entry])
    assert parent_rows[0]["llm_label"] == "Parent Label"
    assert not parent_rows[1].get("llm_label")

    child_rows = make_rows()
    child_entry = _label_entry(["a", "b"], "Child Label")
    child_entry["payload"]["target_role"] = "leaf"
    child_entry["payload"]["target_level"] = 1
    replay_refinements(child_rows, [child_entry])
    assert child_rows[1]["llm_label"] == "Child Label"
    assert not child_rows[0].get("llm_label")


def test_merge_label_regeneration_replay(monkeypatch):
    """Regression guard: a label on a merge target anchors to the post-merge
    union in the journal and replays after regeneration renumbers ids."""
    from pathlib import Path

    from batho.core.config import loader
    from batho.modules.graph.community_decisions import (
        CommunityDecisions,
        apply_decisions,
        compute_bundle_hash,
        journal_entries_for_decisions,
    )

    monkeypatch.setattr(
        loader, "get_active_root", lambda: Path("/tmp/batho-replay-test")
    )
    graph = _fake_graph()
    rows = _full_rows()
    auth_members = ["auth_1", "auth_2", "auth_3"]
    ext_members = ["ext_1", "ext_2", "ext_3"]
    bundle_hash = compute_bundle_hash(rows, graph)
    decisions = CommunityDecisions.model_validate(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [
                {
                    "community_id": 0,
                    "name": "United Pipeline",
                    "member_digest": compute_member_digest(auth_members),
                }
            ],
            "merges": [
                {
                    "into": 0,
                    "members": [1],
                    "evidence": ["same parent dir src"],
                    "member_digests": [
                        compute_member_digest(auth_members),
                        compute_member_digest(ext_members),
                    ],
                }
            ],
        }
    )
    applied_rows, errors, stats = apply_decisions(
        decisions,
        rows,
        graph,
        bundle_hash,
        min_community_entities=3,
    )
    assert errors == []
    assert stats["applied"] == 2
    entries = journal_entries_for_decisions(decisions, applied_rows)
    label_entry = next(e for e in entries if e["op"] == "label")
    assert sorted(label_entry["member_ids"]) == sorted(auth_members + ext_members)

    # Simulate regeneration: same membership under different community ids.
    fresh = copy.deepcopy(rows)
    renumber = {0: 42, 1: 7, 2: 99}
    for row in fresh:
        row["community_id"] = renumber[row["community_id"]]
        if row.get("parent_id") is not None:
            row["parent_id"] = renumber.get(row["parent_id"], row["parent_id"])
    report = replay_refinements(
        fresh,
        entries,
        graph,
        min_size=3,
        max_card_tokens=200,
    )
    assert report["counts"]["replayed"] == 2
    assert report["counts"]["dead"] == 0
    union_row = next(
        r
        for r in fresh
        if sorted(r["member_entity_ids"]) == sorted(auth_members + ext_members)
        and r.get("absorbed_into") is None
    )
    assert union_row["llm_label"] == "United Pipeline"


def test_label_on_already_absorbed_row_rejected(monkeypatch):
    from pathlib import Path

    from batho.core.config import loader
    from batho.modules.graph.community_decisions import (
        CommunityDecisions,
        apply_decisions,
        compute_bundle_hash,
    )

    monkeypatch.setattr(
        loader, "get_active_root", lambda: Path("/tmp/batho-replay-test")
    )
    graph = _fake_graph()
    rows = _full_rows()
    rows[1]["absorbed_into"] = 0
    decisions = CommunityDecisions.model_validate(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [
                {
                    "community_id": 1,
                    "name": "Dead Label",
                    "member_digest": compute_member_digest(["ext_1", "ext_2", "ext_3"]),
                }
            ],
        }
    )
    new_rows, errors, _stats = apply_decisions(
        decisions,
        rows,
        graph,
        compute_bundle_hash(rows, graph),
    )
    assert new_rows is None
    assert any("absorbed" in error for error in errors)
