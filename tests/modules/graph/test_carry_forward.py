"""Carry-forward + community-card micro-behavior tests (finding 742f9094aa40).

Pins:
- ``card["parent_label"]`` is populated and feeds ``card_input_hash`` —
  dropping it would silently re-key every carried label
  (community_labels.py:340, :398-403). Assertions are relational
  (presence / match-mismatch), never exact hash values.
- carry-forward negative path: a digest mismatch means no re-stamp — the
  ``continue`` after :449.
- carry-forward empty path: ``carry_forward_labels(rows, None/[], g) == 0``
  early return (:429-435).
"""

from __future__ import annotations

from unittest.mock import MagicMock

from batho.modules.graph.community_labels import (
    build_community_card,
    card_input_hash,
    carry_forward_labels,
)


class _E:
    def __init__(self, eid, file, name, metadata=None):
        self.id = eid
        self.file = file
        self.name = name
        self.type = "FUNCTION"
        self.signature = f"def {name}():"
        self.metadata = metadata or {}


class _R:
    def __init__(self, s, t):
        self.source_id = s
        self.target_id = t


def _graph():
    g = MagicMock()
    g.entities = {
        f"e{i}": _E(f"e{i}", f"auth/f{i}.py", f"auth_handler_{i}")
        for i in range(5)
    }
    g.entities["e0"].metadata = {"bsg.domain": "auth"}
    g.relationships = [_R("e0", "e1"), _R("e1", "e2"), _R("e2", "x_out")]
    g.degree_by_endpoint = lambda eid: 2 if eid == "e1" else 1
    return g


def _row(**over):
    r = {
        "community_id": 1, "name": "e1", "entity_count": 5, "file_count": 3,
        "top_entities": ["auth_handler_1"], "description": "d",
        "file_paths": ["auth/f0.py", "auth/f1.py", "auth/f2.py"],
        "member_entity_ids": ["e0", "e1", "e2", "e3", "e4"],
        "is_singleton": False, "heuristic_label": "Auth",
        "parent_id": None, "level": 0,
        "llm_label": None, "label_source": None,
        "label_input_hash": None, "label_model": None,
    }
    r.update(over)
    return r


class TestParentLabelInCard:
    def test_parent_label_lands_in_card(self):
        g = _graph()
        card = build_community_card(_row(), g, parent_label="Auth Domain")
        assert card["parent_label"] == "Auth Domain"

    def test_parent_label_defaults_to_none(self):
        g = _graph()
        card = build_community_card(_row(), g)
        assert card["parent_label"] is None

    def test_parent_label_changes_card_hash(self):
        """parent_label feeds card_input_hash — a changed parent label must
        re-key the digest, otherwise a parent's new llm_label would
        silently carry a stale child digest."""
        g = _graph()
        with_parent = card_input_hash(
            build_community_card(_row(), g, parent_label="Auth Domain")
        )
        without_parent = card_input_hash(
            build_community_card(_row(), g, parent_label=None)
        )
        other_parent = card_input_hash(
            build_community_card(_row(), g, parent_label="Billing Domain")
        )
        assert with_parent != without_parent
        assert with_parent != other_parent

    def test_card_hash_excludes_community_id(self):
        """community_id stays in the card for the model but is excluded
        from the hash — ids are detection-order dependent, and hashing them
        would break carry-forward on exactly the rebuilds it exists for."""
        g = _graph()
        h1 = card_input_hash(build_community_card(_row(community_id=1), g))
        h7 = card_input_hash(build_community_card(_row(community_id=7), g))
        assert h1 == h7


class TestCarryForward:
    def test_label_carried_when_card_unchanged(self):
        """Positive path: rebuilds serialize fresh rows with empty llm_*
        columns; carry-forward re-stamps them keyed on card_input_hash —
        never community_id, which shifts with detection order."""
        g = _graph()
        prev = _row(llm_label="Auth Handlers", label_source="llm",
                    label_model="m1")
        prev["label_input_hash"] = card_input_hash(
            build_community_card(prev, g)
        )
        # same membership/files, DIFFERENT community_id — detection order moved
        rows = [_row(community_id=7)]
        assert carry_forward_labels(rows, [prev], g) == 1
        assert rows[0]["llm_label"] == "Auth Handlers"
        assert rows[0]["label_source"] == "llm"
        assert rows[0]["label_model"] == "m1"
        assert rows[0]["label_input_hash"] == prev["label_input_hash"]

    def test_label_dropped_when_membership_changes(self):
        """Negative path: changed membership → different card digest →
        no re-stamp; the row's llm_label stays absent."""
        g = _graph()
        prev = _row(llm_label="Auth", label_source="llm", label_model="m")
        prev["label_input_hash"] = card_input_hash(
            build_community_card(prev, g)
        )
        rows = [_row(member_entity_ids=["e0", "e1"], entity_count=2)]
        assert carry_forward_labels(rows, [prev], g) == 0
        assert rows[0]["llm_label"] is None
        assert rows[0]["label_source"] is None

    def test_no_prev_rows_noop(self):
        """None/empty prev_rows → 0 carried, rows untouched (early return
        before any card work)."""
        rows = [_row()]
        assert carry_forward_labels(rows, None, _graph()) == 0
        assert carry_forward_labels(rows, [], _graph()) == 0
        assert rows[0]["llm_label"] is None
        assert rows[0]["label_input_hash"] is None

    def test_prev_rows_without_label_source_ignored(self):
        """A prev row with a digest but no label_source (e.g. heuristic-only)
        is not a carry-forward key."""
        g = _graph()
        prev = _row()
        prev["label_input_hash"] = card_input_hash(
            build_community_card(prev, g)
        )
        # label_source stays None → by_hash is empty → 0 carried
        rows = [_row()]
        assert carry_forward_labels(rows, [prev], g) == 0
        assert rows[0]["llm_label"] is None
