"""tests/integration/modules/graph/test_graph_community_decisions_apply_semantics.py — behaviour-split from tests/integration/modules/graph/test_graph_community_decisions.py."""

from __future__ import annotations

import argparse

import json

from collections import Counter

from pathlib import Path

from unittest.mock import MagicMock

import pytest

from pydantic import ValidationError

from batho.modules.graph.community_decisions import (
    SCHEMA_ID,
    CommunityDecisions,
    LabelDecision,
    MergeDecision,
    SplitDecision,
    apply_decisions,
    build_candidates,
    compute_bundle_hash,
    compute_member_digest,
)
from tests.integration.cli.test_cli_communities_apply import _run_cli
from tests.integration.modules.graph.test_graph_community_decisions import _export_bundle
from tests.integration.modules.graph.test_graph_community_decisions import _graph
from tests.integration.modules.graph.test_graph_community_decisions import _hash
from tests.integration.modules.graph.test_graph_community_decisions import _hierarchical_rows
from tests.integration.modules.graph.test_graph_community_decisions import _rows
from tests.integration.modules.graph.test_graph_community_decisions import built_repo

FIXTURE_FILES: dict[str, str] = {
    "src/auth.py": (
        "def hash_token(t):\n"
        "    return t[::-1]\n"
        "\n"
        "def verify(t):\n"
        "    return hash_token(t) == t\n"
        "\n"
        "def login(t):\n"
        "    return verify(t)\n"
    ),
    "src/extra.py": (
        "def audit_log(m):\n"
        "    return m\n"
        "\n"
        "def audit_warn(m):\n"
        "    return audit_log(m)\n"
        "\n"
        "def audit_info(m):\n"
        "    return audit_log(m)\n"
    ),
    "app/billing.py": (
        "def charge(a):\n"
        "    return a * 2\n"
        "\n"
        "def invoice(a):\n"
        "    return charge(a) + 1\n"
        "\n"
        "def refund(a):\n"
        "    return charge(a) - 1\n"
    ),
}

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








class TestApplySemantics:
    def test_label_applies_with_provenance(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[
                LabelDecision(
                    community_id=0,
                    name="Auth Core",
                    confidence="high",
                )
            ],
        )
        new_rows, errors, stats = apply_decisions(
            decisions,
            _rows(),
            _graph(),
            _hash(),
            source="claude-code",
            model="claude-haiku",
        )
        assert errors == []
        row = new_rows[0]
        assert row["llm_label"] == "Auth Core"
        assert row["label_source"] == "agent:claude-code"
        assert row["label_model"] == "claude-haiku"
        assert stats["applied"] == 1

    def test_split_creates_children(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            splits=[
                SplitDecision(
                    community_id=0,
                    sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                    evidence=["hashing vs session"],
                    names=["Token Hashing", "Session Verify"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert errors == []
        children = [r for r in new_rows if r["parent_id"] == 0]
        assert len(children) == 2
        assert [c["name"] for c in children] == ["Token Hashing", "Session Verify"]
        assert all(c["level"] == 1 for c in children)
        assert children[0]["community_id"] != children[1]["community_id"]
        # parent keeps its full member set
        parent = next(r for r in new_rows if r["community_id"] == 0)
        assert len(parent["member_entity_ids"]) == 3

    def test_idempotent_re_apply_is_noop(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=0, name="Auth Core")],
            merges=[
                MergeDecision(
                    into=0,
                    members=[1],
                    evidence=["same src/ dir"],
                )
            ],
        )
        rows = _rows()
        g = _graph()
        h = _hash()
        new_rows, errors, _ = apply_decisions(decisions, rows, g, h)
        assert errors == []
        # re-apply against the ALREADY-APPLIED rows: no-op, no hash gate trip
        new_rows2, errors2, stats2 = apply_decisions(decisions, new_rows, g, h)
        assert errors2 == []
        assert stats2.get("noop") == 1
        assert new_rows2 == new_rows

    def test_merge_updates_ancestor_rows(self):
        """Level-2 fix: folding a child community into a sibling must grow
        EVERY ancestor row (parent = union of non-absorbed children), not
        just the absorber — otherwise parents under-count their subtrees."""
        rows = _rows()
        # give row 0 a parent (interior row 90) and row 1 the same parent
        rows[0]["parent_id"] = 90
        rows[1]["parent_id"] = 90
        rows[0]["level"] = 1
        rows[1]["level"] = 1
        rows.append(
            {
                "community_id": 90,
                "name": "src Parent",
                "entity_count": 6,
                "file_count": 2,
                "top_entities": [],
                "description": "",
                "file_paths": ["src/auth.py", "src/extra.py"],
                "member_entity_ids": [
                    "auth_1",
                    "auth_2",
                    "auth_3",
                    "ext_1",
                    "ext_2",
                    "ext_3",
                ],
                "is_singleton": False,
                "absorbed_into": None,
                "heuristic_label": "src Parent",
                "parent_id": None,
                "level": 0,
                "llm_label": None,
                "label_source": None,
                "label_input_hash": None,
                "label_model": None,
            }
        )
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[
                MergeDecision(
                    into=0,
                    members=[1],
                    evidence=["same src/ dir"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, rows, g, h)
        assert errors == []
        by_id = {r["community_id"]: r for r in new_rows}
        # absorber grew to 6
        assert by_id[0]["entity_count"] == 6
        # ancestor 90 must ALSO cover all 6 (union of non-absorbed children;
        # child 1 is a tombstone whose members moved into 0)
        assert by_id[90]["entity_count"] == 6
        assert set(by_id[90]["member_entity_ids"]) == {
            "auth_1",
            "auth_2",
            "auth_3",
            "ext_1",
            "ext_2",
            "ext_3",
        }

    def test_reject_and_manual_review_verdicts_skipped(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[
                MergeDecision(into=0, members=[1], evidence=["x"], verdict="REJECT"),
                MergeDecision(
                    into=0, members=[2], evidence=["y"], verdict="MANUAL_REVIEW"
                ),
            ],
        )
        new_rows, errors, stats = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert errors == []
        assert stats["applied"] == 0 and stats["skipped"] == 2
        assert new_rows == _rows()


class TestPerEntryValidationV2:
    """Spec-03 B3/B4: v2 anchored entries validate per-entry — one drifted
    community skips its own entries, never the siblings."""

    def _digest(self, ids):
        return compute_member_digest(sorted(ids))

    def test_stale_entry_skipped_live_entries_apply(self):
        rows = _rows()
        g = _graph()
        live1 = LabelDecision(
            community_id=0,
            name="Auth Core",
            member_digest=self._digest(["auth_1", "auth_2", "auth_3"]),
        )
        live2 = LabelDecision(
            community_id=2,
            name="Billing",
            member_digest=self._digest(["bill_1", "bill_2", "bill_3"]),
        )
        stale = LabelDecision(
            community_id=1,
            name="Extra",
            member_digest=self._digest(["ext_1", "ext_2", "WRONG"]),
        )
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "labels": [live1.model_dump(), live2.model_dump(), stale.model_dump()],
            }
        )
        # NOTE: hash deliberately mismatched — anchored entries must not care
        new_rows, errors, stats = apply_decisions(
            decisions, rows, g, "0000000000000000"
        )
        assert errors == []
        assert stats["applied"] == 2
        assert stats["stale_skipped"] == 1
        by_id = {r["community_id"]: r for r in new_rows}
        assert by_id[0]["llm_label"] == "Auth Core"
        assert by_id[2]["llm_label"] == "Billing"
        assert by_id[1]["llm_label"] is None
        outcomes = stats["entry_outcomes"]
        stale_outcomes = [o for o in outcomes if o["outcome"] == "stale"]
        assert len(stale_outcomes) == 1
        assert stale_outcomes[0]["reason"] == "membership-drifted"

    def test_gone_community_reports_community_gone(self):
        rows = [r for r in _rows() if r["community_id"] != 1]
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": 1,
                        "name": "Ghost",
                        "member_digest": self._digest(["ext_1", "ext_2", "ext_3"]),
                    }
                ],
            }
        )
        new_rows, errors, stats = apply_decisions(
            decisions, rows, _graph(), "0000000000000000"
        )
        assert errors == []
        assert stats["applied"] == 0
        outcome = stats["entry_outcomes"][0]
        assert outcome["outcome"] == "stale"
        assert outcome["reason"] == "community-gone"

    def test_unanchored_entry_uses_hash_gate(self):
        rows = _rows()
        g = _graph()
        anchored = LabelDecision(
            community_id=0,
            name="Auth Core",
            member_digest=self._digest(["auth_1", "auth_2", "auth_3"]),
        )
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                # correct hash — unanchored entry goes live
                "based_on_label_input_hash": _hash(),
                "labels": [
                    anchored.model_dump(),
                    {"community_id": 2, "name": "Billing"},
                ],
            }
        )
        new_rows, errors, stats = apply_decisions(decisions, rows, g, _hash())
        assert errors == []
        assert stats["applied"] == 2

    def test_unanchored_entry_stale_under_wrong_hash(self):
        rows = _rows()
        g = _graph()
        anchored = LabelDecision(
            community_id=0,
            name="Auth Core",
            member_digest=self._digest(["auth_1", "auth_2", "auth_3"]),
        )
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "based_on_label_input_hash": _hash(),
                "labels": [
                    anchored.model_dump(),
                    {"community_id": 2, "name": "Billing"},
                ],
            }
        )
        # pass a DIFFERENT current hash — unanchored entry goes stale,
        # anchored entry still applies (never consults the hash)
        new_rows, errors, stats = apply_decisions(
            decisions, rows, g, "ffffffffffffffff"
        )
        assert errors == []
        assert stats["applied"] == 1
        assert stats["stale_skipped"] == 1
        by_id = {r["community_id"]: r for r in new_rows}
        assert by_id[0]["llm_label"] == "Auth Core"
        assert by_id[2]["llm_label"] is None

    def test_merge_anchor_digest_set_semantics(self):
        rows = _rows()
        g = _graph()
        # anchors are the per-community digests copied from the export —
        # one for `into`, one per member, order-free set comparison
        anchors = [
            self._digest(["auth_1", "auth_2", "auth_3"]),
            self._digest(["ext_1", "ext_2", "ext_3"]),
        ]
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "merges": [
                    {
                        "into": 0,
                        "members": [1],
                        "evidence": ["same src/ dir"],
                        "member_digests": anchors,
                    }
                ],
            }
        )
        new_rows, errors, stats = apply_decisions(
            decisions, rows, g, "0000000000000000"
        )
        assert errors == [], errors
        assert stats["applied"] == 1
        by_id = {r["community_id"]: r for r in new_rows}
        assert by_id[1]["absorbed_into"] == 0

    def test_v1_path_unchanged_file_fatal(self):
        rows = _rows()
        g = _graph()
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=0, name="Auth Core")],
        )
        # v1: wrong hash rejects the whole file even for a perfectly
        # valid entry — unchanged legacy semantics
        new_rows, errors, stats = apply_decisions(
            decisions, rows, g, "ffffffffffffffff"
        )
        assert new_rows is None
        assert any("stale_decisions" in e for e in errors)

    def test_all_stale_is_clean_noop(self):
        rows = _rows()
        decisions = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": 0,
                        "name": "X",
                        "member_digest": self._digest(["nope"]),
                    }
                ],
            }
        )
        new_rows, errors, stats = apply_decisions(
            decisions, rows, _graph(), "0000000000000000"
        )
        assert errors == []
        assert stats["applied"] == 0
        assert stats.get("noop") == 1
