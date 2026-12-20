"""Tests for refinement replay (spec-03 Phase C/D)."""

from __future__ import annotations

import copy

from batho.modules.graph.community_decisions import compute_member_digest
from batho.modules.graph.community_replay import replay_from_journal, replay_refinements


def _rows(*specs):
    """specs: (community_id, [members]) — builds minimal live-leaf rows."""
    return [
        {
            "community_id": cid,
            "name": f"comm{cid}",
            "parent_id": None,
            "level": 0,
            "member_entity_ids": sorted(members),
            "entity_count": len(members),
            "absorbed_into": None,
            "heuristic_label": f"comm{cid}",
        }
        for cid, members in specs
    ]


def _entry(op, members, payload=None):
    members = sorted(members)
    return {
        "schema": "batho.agent_journal.v1",
        "op": op,
        "payload": payload or {},
        "member_digest": compute_member_digest(members),
        "member_ids": members,
        "source_file": "test.json",
    }


def _merge_entry(members):
    return _entry("merge", members, {"evidence": ["e"]})


def _label_entry(members, name):
    return _entry("label", members, {"name": name, "confidence": "high"})


def _split_entry(members, sub_groups, names=None):
    return _entry("split", members, {"sub_groups": sub_groups, "names": names, "evidence": ["e"]})


def test_merge_replay_reunites_renumbered_fragments():
    """Detection renumbered everything (21→7, 49→3) — digest matching must
    see through it and reconstitute the union."""
    rows = _rows((7, ["a", "b"]), (3, ["c", "d"]), (9, ["z"]))
    journal = [_merge_entry(["a", "b", "c", "d"])]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 1
    absorber = next(r for r in rows if r.get("absorbed_into") is None and len(r.get("member_entity_ids") or []) == 4)
    assert sorted(absorber["member_entity_ids"]) == ["a", "b", "c", "d"]
    absorbed = [r for r in rows if r.get("absorbed_into") is not None]
    assert len(absorbed) == 1
    assert absorbed[0]["absorbed_into"] == absorber["community_id"]


def test_merge_already_present_when_union_exists():
    rows = _rows((5, ["a", "b", "c", "d"]))
    report = replay_refinements(rows, [_merge_entry(["a", "b", "c", "d"])])
    assert report["counts"]["already_present"] == 1
    assert report["counts"]["replayed"] == 0


def test_merge_dead_when_membership_changed():
    rows = _rows((7, ["a", "b"]), (3, ["c", "d", "NEW"]))
    report = replay_refinements(rows, [_merge_entry(["a", "b", "c", "d"])])
    assert report["counts"]["dead"] == 1
    assert report["counts"]["replayed"] == 0
    # rows untouched
    assert all(r.get("absorbed_into") is None for r in rows)


def test_merge_never_fuzzy_even_when_threshold_set():
    """Structural mutations demand exactness — a 90% guess is not enough."""
    rows = _rows((7, ["a", "b"]), (3, ["c", "d", "drifted"]))
    report = replay_refinements(rows, [_merge_entry(["a", "b", "c", "d"])], overlap_threshold=0.5)
    assert report["counts"]["dead"] == 1
    assert report["counts"]["replayed"] == 0
    assert report["counts"]["replayed_fuzzy"] == 0


def test_label_exact_replay_on_renumbered_row():
    rows = _rows((42, ["a", "b"]))
    report = replay_refinements(rows, [_label_entry(["a", "b"], "Arrow Backend")])
    assert report["counts"]["replayed"] == 1
    assert rows[0]["llm_label"] == "Arrow Backend"
    assert rows[0]["label_source"] == "agent:replay"


def test_label_dead_when_membership_fragmented():
    """The labelled whole split into pieces — the label honestly dies."""
    rows = _rows((7, ["a"]), (3, ["b"]))
    report = replay_refinements(rows, [_label_entry(["a", "b"], "L")])
    assert report["counts"]["dead"] == 1
    assert all("llm_label" not in r for r in rows)


def test_label_fuzzy_replay_with_threshold():
    rows = _rows((7, ["a", "b", "drift1", "drift2", "drift3", "drift4", "drift5", "d6", "d7"]))
    # recorded 10 members, overlap 8/12 = 0.66 — hmm compute: recorded = a,b + 8 olds
    recorded = ["a", "b", "d7", "d6", "drift5", "drift4", "drift3", "drift2", "x", "y"]
    # members ∩ recorded = 8 (a,b,d7,d6,drift5,drift4,drift3,drift2); union = 11
    report = replay_refinements(rows, [_label_entry(recorded, "Fuzz")], overlap_threshold=0.7)
    assert report["counts"]["replayed_fuzzy"] == 1
    assert rows[0]["llm_label"] == "Fuzz"


def test_label_exact_only_by_default():
    rows = _rows((7, ["a", "b", "drifted"]))
    report = replay_refinements(rows, [_label_entry(["a", "b"], "L")])
    assert report["counts"]["dead"] == 1
    assert "llm_label" not in rows[0]


def test_merge_before_label_ordering():
    """The label digest keys to the UNION membership — it can only match
    after the merge has reconstituted the union. Ordering is load-bearing."""
    rows = _rows((7, ["a", "b"]), (3, ["c", "d"]))
    journal = [
        _label_entry(["a", "b", "c", "d"], "United"),
        _merge_entry(["a", "b", "c", "d"]),
    ]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 2
    union = next(r for r in rows if len(r.get("member_entity_ids") or []) == 4)
    assert union["llm_label"] == "United"


def test_split_replay_partitions_single_row():
    rows = _rows((9, ["a", "b", "c", "d"]))
    journal = [_split_entry(["a", "b", "c", "d"], [["a", "b"], ["c", "d"]], names=["X", "Y"])]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 1
    children = [r for r in rows if r.get("parent_id") == 9]
    assert len(children) == 2
    assert sorted(c["name"] for c in children) == ["X", "Y"]
    parent = next(r for r in rows if r["community_id"] == 9)
    # apply parity (_rederive_interiors): the parent keeps the union of its
    # children's members — interior rows are excluded from live-leaf
    # coverage accounting, so no double-count.
    assert parent["member_entity_ids"] == ["a", "b", "c", "d"]
    assert parent["entity_count"] == 4


def test_split_dead_when_target_fragmented():
    rows = _rows((7, ["a", "b"]), (3, ["c", "d"]))
    journal = [_split_entry(["a", "b", "c", "d"], [["a", "b"], ["c", "d"]])]
    report = replay_refinements(rows, journal)
    assert report["counts"]["dead"] == 1


def test_conflict_skips_later_entry():
    rows = _rows((7, ["a", "b"]), (3, ["c"]), (5, ["d"]))
    journal = [
        _merge_entry(["a", "b", "c"]),
        _merge_entry(["c", "d"]),  # overlaps first on entity c
    ]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 1
    assert report["counts"]["conflict"] == 1


def test_replay_is_idempotent():
    rows = _rows((7, ["a", "b"]), (3, ["c", "d"]), (9, ["e", "f", "g", "h"]))
    journal = [
        _merge_entry(["a", "b", "c", "d"]),
        _split_entry(["e", "f", "g", "h"], [["e", "f"], ["g", "h"]], names=["S1", "S2"]),
        _label_entry(["a", "b", "c", "d"], "U"),
    ]
    replay_refinements(rows, journal)
    report2 = replay_refinements(rows, journal)
    assert report2["counts"]["replayed"] == 0
    assert report2["counts"]["already_present"] == 3
    assert report2["counts"]["dead"] == 0


def test_split_second_replay_reports_already_present_not_dead():
    """F2: after a split replays, the parent is interior and excluded from
    the live-leaf index — covering rows are the children. The hoisted
    already-present check must fire before the single-row dead gate."""
    rows = _rows((9, ["a", "b", "c", "d"]))
    journal = [_split_entry(["a", "b", "c", "d"], [["a", "b"], ["c", "d"]])]
    report1 = replay_refinements(rows, journal)
    assert report1["counts"]["replayed"] == 1
    report2 = replay_refinements(rows, journal)
    assert report2["counts"]["already_present"] == 1
    assert report2["counts"]["dead"] == 0
    assert report2["counts"]["replayed"] == 0


def test_empty_journal_noop():
    rows = _rows((7, ["a"]))
    report = replay_refinements(rows, [])
    assert report["counts"]["entries"] == 0
    assert rows[0].get("llm_label") is None


# ----------------------------------------------------------------------
# F1 — apply-vs-replay structural equivalence + schema completeness
# ----------------------------------------------------------------------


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


def _fake_graph():
    from unittest.mock import MagicMock

    g = MagicMock()
    g.entities = {
        "auth_1": _E("auth_1", "src/auth.py", "hash_token"),
        "auth_2": _E("auth_2", "src/auth.py", "verify"),
        "auth_3": _E("auth_3", "src/auth.py", "login"),
        "ext_1": _E("ext_1", "src/extra.py", "audit_log"),
        "ext_2": _E("ext_2", "src/extra.py", "audit_warn"),
        "ext_3": _E("ext_3", "src/extra.py", "audit_info"),
        "bill_1": _E("bill_1", "app/billing.py", "charge"),
        "bill_2": _E("bill_2", "app/billing.py", "invoice"),
        "bill_3": _E("bill_3", "app/billing.py", "refund"),
    }
    g.relationships = [
        _R("auth_1", "auth_2"), _R("auth_2", "auth_3"),
        _R("ext_1", "ext_2"), _R("ext_2", "ext_3"),
        _R("bill_1", "bill_2"), _R("bill_2", "bill_3"),
    ]
    g.degree_by_endpoint = lambda eid: 2
    return g


def _full_rows():
    def _row(cid, name, eids, files):
        return {
            "community_id": cid, "name": name, "entity_count": len(eids),
            "file_count": len(files), "top_entities": [eids[0]],
            "description": "d", "file_paths": files,
            "member_entity_ids": list(eids), "is_singleton": False,
            "absorbed_into": None, "heuristic_label": name,
            "parent_id": None, "level": 0,
            "llm_label": None, "label_source": None,
            "label_input_hash": None, "label_model": None,
        }

    return [
        _row(0, "auth_handler", ["auth_1", "auth_2", "auth_3"], ["src/auth.py"]),
        _row(1, "audit_pipeline", ["ext_1", "ext_2", "ext_3"], ["src/extra.py"]),
        _row(2, "billing_core", ["bill_1", "bill_2", "bill_3"], ["app/billing.py"]),
    ]


# Fields replay must derive identically to apply (community_id / parent_id /
# absorbed_into are id references; label_source / label_model are provenance
# and differ by design — "agent:replay" vs "agent:<source>").
_EQ_FIELDS = (
    "name", "heuristic_label", "level", "entity_count", "file_count",
    "file_paths", "member_entity_ids", "is_singleton", "top_entities",
    "description", "llm_label", "label_input_hash",
)


def _projection(rows):
    def key(row):
        return (row.get("level") or 0, tuple(sorted(row.get("member_entity_ids") or [])))

    return {
        key(r): {
            **{k: r.get(k) for k in _EQ_FIELDS},
            "absorbed": r.get("absorbed_into") is not None,
            "has_parent": r.get("parent_id") is not None,
        }
        for r in rows
    }


def test_apply_vs_replay_structural_equivalence():
    """C2 equivalence: ids may differ, structure must be identical. Apply a
    decisions file on one copy; replay the equivalent journal entries on a
    second copy of the same fresh rows; every non-id field must match —
    including split-parent member unions."""
    from batho.modules.graph.community_decisions import (
        CommunityDecisions,
        apply_decisions,
        compute_bundle_hash,
        journal_entries_for_decisions,
    )

    graph = _fake_graph()
    rows = _full_rows()
    decisions = CommunityDecisions.model_validate({
        "schema": "batho.community_decisions.v1",
        "based_on_label_input_hash": compute_bundle_hash(rows, graph),
        "labels": [{"community_id": 0, "name": "United Pipeline"}],
        "merges": [{"into": 0, "members": [1], "evidence": ["same parent dir src"]}],
        "splits": [{
            "community_id": 2,
            "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
            "names": ["Charge", "Billing IO"],
            "evidence": ["two roles"],
        }],
    })
    applied_rows, errors, stats = apply_decisions(
        decisions, rows, graph, compute_bundle_hash(rows, graph),
        min_community_entities=3,
    )
    assert errors == []
    assert stats["applied"] == 3

    entries = journal_entries_for_decisions(decisions, applied_rows)
    replayed_rows = copy.deepcopy(rows)
    report = replay_refinements(
        replayed_rows, entries, graph, min_size=3, max_card_tokens=200,
    )
    assert report["counts"]["replayed"] == 3
    assert report["counts"]["dead"] == 0

    assert _projection(replayed_rows) == _projection(applied_rows)


def test_split_children_no_nulls_after_ipc_roundtrip(tmp_path):
    """file_count / is_singleton are nullable=False columns — replayed split
    children must survive write_simple_ipc without nulls."""
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import (
        read_ipc_table,
        write_simple_ipc,
    )

    rows = _full_rows()
    graph = _fake_graph()
    journal = [
        _split_entry(
            ["bill_1", "bill_2", "bill_3"],
            [["bill_1"], ["bill_2", "bill_3"]],
            names=["Charge", "Billing IO"],
        )
    ]
    report = replay_refinements(rows, journal, graph, min_size=3)
    assert report["counts"]["replayed"] == 1

    path = tmp_path / "communities.ipc"
    write_simple_ipc(rows, COMMUNITIES_SCHEMA, path)
    back = read_ipc_table(path).to_pylist()
    assert len(back) == len(rows)
    for row in back:
        assert row["file_count"] is not None
        assert row["is_singleton"] is not None
        assert row["entity_count"] is not None
    children = [r for r in back if r.get("parent_id") == 2]
    assert len(children) == 2
    for child in children:
        assert child["file_paths"] == ["app/billing.py"]
        assert child["label_input_hash"]


# ----------------------------------------------------------------------
# F3 — stale last_replay.json cleanup
# ----------------------------------------------------------------------


def _bundle_layout(tmp_path):
    bundle_dir = tmp_path / ".batho" / "artifact"
    agent_dir = tmp_path / ".batho" / "agent"
    agent_dir.mkdir(parents=True)
    bundle_dir.mkdir(parents=True)
    return bundle_dir, agent_dir


def test_stale_report_removed_when_replay_disabled(tmp_path):
    bundle_dir, agent_dir = _bundle_layout(tmp_path)
    report_file = agent_dir / "last_replay.json"
    report_file.write_text('{"schema": "batho.agent_replay_report.v1"}', encoding="utf-8")

    result = replay_from_journal(
        [], bundle_dir, {"refinement_replay": {"enabled": False}},
    )
    assert result is None
    assert not report_file.exists()


def test_stale_report_removed_when_journal_empty(tmp_path):
    bundle_dir, agent_dir = _bundle_layout(tmp_path)
    report_file = agent_dir / "last_replay.json"
    report_file.write_text('{"schema": "batho.agent_replay_report.v1"}', encoding="utf-8")

    result = replay_from_journal([], bundle_dir, {"refinement_replay": {"enabled": True}})
    assert result is None
    assert not report_file.exists()


def test_report_written_when_replay_runs(tmp_path):
    bundle_dir, agent_dir = _bundle_layout(tmp_path)
    journal = agent_dir / "journal.jsonl"
    import json as _json

    journal.write_text(
        _json.dumps(_label_entry(["a", "b"], "L")) + "\n", encoding="utf-8",
    )
    rows = _rows((7, ["a", "b"]))
    result = replay_from_journal(rows, bundle_dir, None)
    assert result is not None
    assert result["counts"]["replayed"] == 1
    assert (agent_dir / "last_replay.json").exists()


# ----------------------------------------------------------------------
# ARCH-GRAPH-021: labels on interior/parent communities are replayable
# ----------------------------------------------------------------------


def _interior_rows():
    def row(cid, members, parent=None, level=0):
        return {
            "community_id": cid,
            "name": f"comm{cid}",
            "parent_id": parent,
            "level": level,
            "member_entity_ids": sorted(members),
            "entity_count": len(members),
            "absorbed_into": None,
            "heuristic_label": f"comm{cid}",
        }

    return [
        row(90, ["a", "b", "c", "d"], level=0),
        row(1, ["a", "b"], parent=90, level=1),
        row(2, ["c", "d"], parent=90, level=1),
    ]


def test_arch_graph_021_split_parent_label_replays():
    """A label recorded for a target that becomes interior after replaying a
    split must replay onto the parent union row — never `membership-fragmented`."""
    rows = _rows((9, ["a", "b", "c", "d"]))
    journal = [
        _label_entry(["a", "b", "c", "d"], "Split Parent"),
        _split_entry(
            ["a", "b", "c", "d"],
            [["a", "b"], ["c", "d"]],
            names=["AB", "CD"],
        ),
    ]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 2
    assert report["counts"]["dead"] == 0
    assert report["dead"] == []
    parent = next(r for r in rows if r["community_id"] == 9)
    assert parent["llm_label"] == "Split Parent"
    children = [r for r in rows if r.get("parent_id") == 9]
    assert len(children) == 2
    assert all(not c.get("llm_label") for c in children)


def test_arch_graph_021_natural_interior_parent_label_replays():
    rows = _interior_rows()
    journal = [_label_entry(["a", "b", "c", "d"], "Parent Label")]
    report = replay_refinements(rows, journal)
    assert report["counts"]["replayed"] == 1
    assert report["counts"]["dead"] == 0
    parent = next(r for r in rows if r["community_id"] == 90)
    assert parent["llm_label"] == "Parent Label"


def test_arch_graph_021_apply_split_target_label_journals_interior_and_replays(
    monkeypatch,
):
    """Apply a label on a split target: the journal anchors post-transform
    membership + target role, and regeneration replay lands it on the parent."""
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
    bundle_hash = compute_bundle_hash(rows, graph)
    decisions = CommunityDecisions.model_validate({
        "schema": "batho.community_decisions.v1",
        "based_on_label_input_hash": bundle_hash,
        "labels": [{
            "community_id": 2,
            "name": "Billing Split Parent",
        }],
        "splits": [{
            "community_id": 2,
            "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
            "names": ["Charge", "Billing IO"],
            "evidence": ["two roles"],
        }],
    })
    applied_rows, errors, _stats = apply_decisions(
        decisions, rows, graph, bundle_hash, min_community_entities=3,
    )
    assert errors == []
    entries = journal_entries_for_decisions(decisions, applied_rows)
    label_entry = next(e for e in entries if e["op"] == "label")
    assert sorted(label_entry["member_ids"]) == ["bill_1", "bill_2", "bill_3"]
    assert label_entry["payload"].get("target_role") == "interior"

    fresh = copy.deepcopy(rows)
    for row in fresh:
        row["community_id"] += 100
    report = replay_refinements(
        fresh, entries, graph, min_size=3, max_card_tokens=200,
    )
    assert report["counts"]["dead"] == 0
    assert report["counts"]["replayed"] == 2
    parent = next(
        r
        for r in fresh
        if sorted(r["member_entity_ids"]) == ["bill_1", "bill_2", "bill_3"]
        and r.get("parent_id") is None
    )
    assert parent["llm_label"] == "Billing Split Parent"


def test_arch_graph_021_duplicate_membership_target_role_disambiguates(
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


# ----------------------------------------------------------------------
# ARCH-GRAPH-022: merge + label regeneration replay (already fixed)
# ----------------------------------------------------------------------


def test_arch_graph_022_merge_label_regeneration_replay(monkeypatch):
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
    decisions = CommunityDecisions.model_validate({
        "schema": "batho.community_decisions.v2",
        "labels": [{
            "community_id": 0,
            "name": "United Pipeline",
            "member_digest": compute_member_digest(auth_members),
        }],
        "merges": [{
            "into": 0,
            "members": [1],
            "evidence": ["same parent dir src"],
            "member_digests": [
                compute_member_digest(auth_members),
                compute_member_digest(ext_members),
            ],
        }],
    })
    applied_rows, errors, stats = apply_decisions(
        decisions, rows, graph, bundle_hash, min_community_entities=3,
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
        fresh, entries, graph, min_size=3, max_card_tokens=200,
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


def test_arch_graph_022_label_on_already_absorbed_row_rejected(monkeypatch):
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
    decisions = CommunityDecisions.model_validate({
        "schema": "batho.community_decisions.v2",
        "labels": [{
            "community_id": 1,
            "name": "Dead Label",
            "member_digest": compute_member_digest(
                ["ext_1", "ext_2", "ext_3"]
            ),
        }],
    })
    new_rows, errors, _stats = apply_decisions(
        decisions, rows, graph, compute_bundle_hash(rows, graph),
    )
    assert new_rows is None
    assert any("absorbed" in error for error in errors)
