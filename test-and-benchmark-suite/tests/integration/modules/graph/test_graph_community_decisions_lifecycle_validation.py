"""tests/integration/modules/graph/test_graph_community_decisions_lifecycle_validation.py — behaviour-split from tests/integration/modules/graph/test_graph_community_decisions.py."""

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








class TestLifecycleValidation:
    def test_merge_into_interior_row_rejected_before_coverage_loss(self):
        rows = _hierarchical_rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[
                MergeDecision(
                    into=90,
                    members=[2],
                    evidence=["same auth file affinity"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, rows, g, h)
        assert new_rows is None
        assert any("interior row" in e for e in errors)

    def test_already_absorbed_member_cannot_be_again(self):
        rows = _rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        first = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[
                MergeDecision(
                    into=0,
                    members=[1],
                    evidence=["same src directory"],
                )
            ],
        )
        merged, errors, _ = apply_decisions(first, rows, g, h)
        assert errors == [] and merged is not None

        h2 = compute_bundle_hash(merged, g)
        second = CommunityDecisions(
            based_on_label_input_hash=h2,
            merges=[
                MergeDecision(
                    into=2,
                    members=[1],
                    evidence=["mistaken re-merge"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(second, merged, g, h2)
        assert new_rows is None
        assert any("already absorbed" in e for e in errors)

    def test_absorbed_rows_are_not_review_candidates(self):
        rows = _rows()
        rows[1]["absorbed_into"] = 0
        rows[1]["entity_count"] = 1
        candidates = build_candidates(rows, _graph(), min_community_entities=3)
        assert not any(c.get("community_id") == 1 for c in candidates)

    def test_non_approve_merge_does_not_conflict_with_split(self):
        rows = _rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[
                MergeDecision(
                    into=0,
                    members=[1],
                    evidence=["rejected candidate"],
                    verdict="REJECT",
                )
            ],
            splits=[
                SplitDecision(
                    community_id=0,
                    sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                    evidence=["write path versus verification path"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, rows, g, h)
        assert errors == []
        assert new_rows is not None

    def test_label_apply_stamps_carry_forward_hash(self):
        from batho.modules.graph.community_labels import carry_forward_labels

        rows = _rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            labels=[LabelDecision(community_id=0, name="Auth Core")],
        )
        labeled, errors, _ = apply_decisions(decisions, rows, g, h)
        assert errors == [] and labeled is not None
        assert labeled[0]["label_input_hash"]

        fresh = _rows()
        assert carry_forward_labels(fresh, labeled, g, 200) == 1
        assert fresh[0]["llm_label"] == "Auth Core"
        assert fresh[0]["label_input_hash"] == labeled[0]["label_input_hash"]


class TestZeroCommunityBundle:
    def test_empty_bundle_regenerated_not_stale(self, tmp_path):
        """Zero-community runs must overwrite the previous bundle — stale
        rows from an earlier community-bearing run must not survive."""
        import orjson

        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        out = tmp_path / ".batho" / "review"
        out.mkdir(parents=True)
        stale = orjson.dumps({"community_id": 999, "stale": True}) + b"\n"
        (out / "communities.jsonl").write_bytes(stale)
        (out / "candidates.jsonl").write_bytes(stale)
        (out / "stats.json").write_bytes(stale)

        summary = build_community_review_bundle(tmp_path)
        assert summary is not None, "zero-row state must still write a bundle"
        assert summary["communities"] == 0
        assert summary["candidates"] == 0
        assert summary["top_candidates"] == []
        cards = (out / "communities.jsonl").read_bytes()
        cands = (out / "candidates.jsonl").read_bytes()
        assert b"999" not in cards and b"999" not in cands
        stats = json.loads((out / "stats.json").read_text())
        assert stats["communities"] == 0
        assert stats["candidates"] == 0
        assert stats["bundle_hash"] == summary["bundle_hash"]

    def test_empty_bundle_byte_stable(self, tmp_path):
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        out = tmp_path / ".batho" / "review"
        build_community_review_bundle(tmp_path)
        first = (
            (out / "communities.jsonl").read_bytes(),
            (out / "candidates.jsonl").read_bytes(),
            (out / "stats.json").read_bytes(),
        )
        build_community_review_bundle(tmp_path)
        second = (
            (out / "communities.jsonl").read_bytes(),
            (out / "candidates.jsonl").read_bytes(),
            (out / "stats.json").read_bytes(),
        )
        assert first == second


class TestExportReviewRemoved:
    def test_export_review_is_invalid_subcommand(self, capsys):
        """The export-review CLI is removed — the bundle is automatic.
        argparse rejects the unknown choice with SystemExit(2)."""
        with pytest.raises(SystemExit) as exc:
            _run_cli(["communities", "export-review"])
        assert exc.value.code == 2

    def test_remaining_subcommands_intact(self):
        """label/list/apply must remain valid subcommand choices."""
        import argparse as _ap

        from batho.cli.communities import register_communities_parser

        parser = _ap.ArgumentParser()
        sub = parser.add_subparsers(dest="communities_command", required=True)
        register_communities_parser(sub)
        # parse_args with a missing required positional/extra args errors, so
        # probe the choices directly through the parser actions instead.
        choices = set()
        for action in parser._actions:
            if isinstance(action, _ap._SubParsersAction):
                choices |= set(action.choices)

        # top-level registration adds one 'communities'-style parser; the
        # nested subcommands live one level down — collect recursively.
        def _walk(p):
            found = set()
            for a in p._actions:
                if isinstance(a, _ap._SubParsersAction):
                    for name, subp in a.choices.items():
                        found.add(name)
                        found |= _walk(subp)
            return found

        names = _walk(parser)
        assert {"list", "apply"} <= names
        assert "export-review" not in names
        # machine-driven LLM labeling was removed — labeling is agent-driven
        # (decisions.json → apply); no `label` subcommand may resurface.
        assert "label" not in names
