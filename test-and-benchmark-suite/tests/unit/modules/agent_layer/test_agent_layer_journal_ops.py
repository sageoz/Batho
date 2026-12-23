"""tests/modules/agent_layer/test_journal_ops.py

Journal op-union forward compatibility (val_bpb spec PL-1): the new
``plugin_apply`` / ``attempt`` ops flow through the reader, are provably
inert to community replay (counted as skipped_ops, never replayed, never
reported dead), and the replay else-branch can never misroute an unknown
op into _replay_label.
"""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import (
    ATTEMPT_OP,
    COMMUNITY_JOURNAL_OPS,
    PLUGIN_APPLY_OP,
)
from batho.modules.agent_layer.journal import append_journal_entries, read_journal
from batho.modules.graph.community_replay import replay_refinements


def _community_entry(op: str, members: list[str]) -> dict:
    import hashlib

    digest = hashlib.sha256(json.dumps(sorted(members)).encode()).hexdigest()[:16]
    return {
        "op": op,
        "payload": {"name": "x"} if op == "label" else {},
        "member_digest": digest,
        "member_ids": sorted(members),
        "source_file": "decisions.json",
        "run_uuid": None,
    }


def _rows(*member_sets: list[str]) -> list[dict]:
    return [
        {
            "community_id": i,
            "member_entity_ids": list(members),
            "absorbed_into": None,
            "parent_id": None,
            "entity_count": len(members),
        }
        for i, members in enumerate(member_sets)
    ]


def test_read_journal_returns_all_op_kinds(tmp_path: Path) -> None:
    entries = [
        _community_entry("label", ["a", "b"]),
        {
            **_community_entry("label", ["c"]),
            "op": PLUGIN_APPLY_OP,
            "member_digest": None,
            "member_ids": [],
            "payload": {"plugins": [], "run_uuid": "r1"},
        },
        {
            **_community_entry("label", ["d"]),
            "op": ATTEMPT_OP,
            "member_digest": None,
            "member_ids": [],
            "payload": {"attempt_id": "att_x", "decision": {"status": "baseline"}},
        },
    ]
    written = append_journal_entries(tmp_path, entries)
    assert written == 3
    read = read_journal(tmp_path)
    assert [e["op"] for e in read] == ["label", PLUGIN_APPLY_OP, ATTEMPT_OP]


def test_new_ops_are_inert_to_replay(tmp_path: Path) -> None:
    """PL-1: mixed journal — community op replays; plugin_apply/attempt are
    counted in skipped_ops, never replayed, never reported dead, and never
    misrouted into _replay_label (the hardened explicit filter)."""
    entries = [
        _community_entry("label", ["a", "b", "c"]),
        {
            "op": PLUGIN_APPLY_OP,
            "payload": {"plugins": []},
            "member_digest": None,
            "member_ids": [],
            "applied_at": "2026-01-01T00:00:00",
            "source_file": "plugins_apply",
        },
        {
            "op": ATTEMPT_OP,
            "payload": {
                "attempt_id": "att_x",
                "eval": {"val_bpb": 10.0},
                "decision": {"status": "accepted"},
                # member_ids deliberately non-empty: the old
                # else-falls-through-to-label shape would have
                # replayed this as a label — the hardened filter
                # must not.
                "member_ids": ["a", "b", "c"],
            },
            "member_digest": None,
            "applied_at": "2026-01-01T00:00:01",
            "source_file": "batho refine",
        },
        {
            "op": "future_unknown_op",
            "payload": {},
            "member_digest": None,
            "member_ids": ["a"],
            "applied_at": "2026-01-01T00:00:02",
        },
    ]
    rows = _rows(["a", "b", "c"], ["d", "e"])
    report = replay_refinements(rows, entries)
    assert len(report["skipped_ops"]) == 3
    skipped_ops = {s.split(":")[0] for s in report["skipped_ops"]}
    assert skipped_ops == {PLUGIN_APPLY_OP, ATTEMPT_OP, "future_unknown_op"}
    # the label replayed; nothing was misrouted or reported dead
    assert len(report["replayed"]) == 1
    assert report["dead"] == []
    assert report["counts"]["skipped_ops"] == 3


def test_community_ops_constant_matches_replay_worklist() -> None:
    assert COMMUNITY_JOURNAL_OPS == frozenset({"label", "merge", "split"})
