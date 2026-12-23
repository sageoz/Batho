"""tests/integration/modules/graph/test_graph_community_decisions_review_bundle.py — behaviour-split from tests/integration/modules/graph/test_graph_community_decisions.py."""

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








class TestReviewBundle:
    def test_bundle_deterministic_bytes(self, built_repo: Path):
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        out = built_repo / ".batho" / "review"
        build_community_review_bundle(built_repo)
        blob1 = (
            (out / "communities.jsonl").read_bytes(),
            (out / "candidates.jsonl").read_bytes(),
            (out / "stats.json").read_bytes(),
        )
        build_community_review_bundle(built_repo)
        blob2 = (
            (out / "communities.jsonl").read_bytes(),
            (out / "candidates.jsonl").read_bytes(),
            (out / "stats.json").read_bytes(),
        )
        assert blob1 == blob2, "review bundle not byte-stable across rebuilds"

    def test_exported_cards_carry_member_digest(self, built_repo: Path):
        """Spec-03 E1: exported rows echo member_digest matching independent
        recomputation — v2 decisions files are authorable from bundle content."""
        from batho.mcp.community_summaries import load_communities
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )
        from batho.modules.storage.arrow_bundle.bundle import BathoBundle

        build_community_review_bundle(built_repo)
        out = built_repo / ".batho" / "review"
        cards = [
            json.loads(x)
            for x in (out / "communities.jsonl").read_text().strip().splitlines()
        ]
        assert cards, "fixture repo must produce communities"
        db = BathoBundle(built_repo)
        rows = load_communities(db.artifact_dir)
        by_cid = {r["community_id"]: r for r in rows if r.get("absorbed_into") is None}
        for card in cards:
            assert (
                "member_digest" in card
            ), f"card missing member_digest: {sorted(card)}"
            row = by_cid.get(card["community_id"])
            assert row is not None
            want = compute_member_digest(row.get("member_entity_ids") or [])
            assert (
                card["member_digest"] == want
            ), f"echoed digest diverges from recomputation for {card['community_id']}"

    def test_summary_matches_written_files(self, built_repo: Path):
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        summary = build_community_review_bundle(built_repo)
        out = built_repo / ".batho" / "review"
        cards = (out / "communities.jsonl").read_text().strip().splitlines()
        cands = (out / "candidates.jsonl").read_text().strip().splitlines()
        assert len(cards) == summary["communities"]
        assert len(cands) == summary["candidates"]
        stats = json.loads((out / "stats.json").read_text())
        assert stats["bundle_hash"] == summary["bundle_hash"]
        assert len(summary["bundle_hash"]) == 16
        # spec C4: structured top_candidates — first 5 candidates as
        # {kind, community_ids, reason}, deterministically ordered.
        top = summary["top_candidates"]
        assert len(top) <= 5
        for row in top:
            assert set(row) == {"kind", "community_ids", "reason"}
            assert isinstance(row["community_ids"], list)
            assert row["reason"]
        if len(top) > 1:
            assert top == summary["top_candidates"], "deterministic re-slice"

    def test_top_candidates_match_candidate_file_order(self, built_repo: Path):
        """top_candidates must be the FIRST candidates in candidates.jsonl
        order — the same rows the agent sees first."""
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        summary = build_community_review_bundle(built_repo)
        out = built_repo / ".batho" / "review"
        cands = [
            json.loads(x)
            for x in (out / "candidates.jsonl").read_text().strip().splitlines()
        ]
        top = summary["top_candidates"]
        assert len(top) == min(5, len(cands))
        for row, cand in zip(top, cands):
            assert row["kind"] == cand["kind"]
            if cand["kind"] == "name_affinity_pair":
                assert row["community_ids"] == [cand["a"], cand["b"]]
            else:
                assert row["community_ids"] == [cand["community_id"]]

    def test_candidates_bundle_has_no_absolute_paths(self, built_repo: Path):
        """63f145f817d4 acceptance probe: no absolute checkout paths
        anywhere in the agent-facing candidates.jsonl rows."""
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        build_community_review_bundle(built_repo)
        out = built_repo / ".batho" / "review"
        cands = [
            json.loads(x)
            for x in (out / "candidates.jsonl").read_text().strip().splitlines()
        ]

        def _walk(obj):
            if isinstance(obj, str):
                assert not obj.startswith(
                    "/"
                ), f"absolute path leaked into candidates.jsonl: {obj!r}"
            elif isinstance(obj, list):
                for v in obj:
                    _walk(v)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _walk(v)

        for cand in cands:
            _walk(cand)


class TestCliFlow:
    def test_e2e_apply_and_idempotent_reapply(self, built_repo: Path, capsys):
        h = _export_bundle(built_repo)
        decisions_path = built_repo / "decisions.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "based_on_label_input_hash": h,
                    "labels": [
                        {"community_id": 0, "name": "Auth Core", "confidence": "high"}
                    ],
                }
            ),
            encoding="utf-8",
        )

        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions_path),
            ]
        )
        assert rc == 0
        out1 = capsys.readouterr().out

        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions_path),
            ]
        )
        assert rc == 0
        out2 = capsys.readouterr().out
        assert "no-op" in out2, f"second apply not a no-op: {out2}"

        from batho.mcp.community_summaries import load_communities

        rows = load_communities(built_repo / ".batho" / "artifact")
        labeled = [r for r in rows if r.get("llm_label") == "Auth Core"]
        assert len(labeled) == 1
        assert labeled[0]["label_source"] == "agent:cli"

    def test_dry_run_writes_nothing(self, built_repo: Path, capsys):
        from batho.mcp.community_summaries import load_communities

        before = load_communities(built_repo / ".batho" / "artifact")
        h = _export_bundle(built_repo)
        decisions_path = built_repo / "dry.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "based_on_label_input_hash": h,
                    "labels": [{"community_id": 1, "name": "Audit Trail"}],
                }
            ),
            encoding="utf-8",
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                "--dry-run",
                str(decisions_path),
            ]
        )
        assert rc == 0
        after = load_communities(built_repo / ".batho" / "artifact")
        assert before == after, "dry-run must not write"

    def test_stale_decisions_rejected_by_cli(self, built_repo: Path, capsys):
        decisions_path = built_repo / "stale.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "based_on_label_input_hash": "0000000000000000",
                    "labels": [{"community_id": 0, "name": "X"}],
                }
            ),
            encoding="utf-8",
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions_path),
            ]
        )
        assert rc == 1
        assert "stale_decisions" in capsys.readouterr().out

    def test_apply_regenerates_review_bundle(self, built_repo: Path, capsys):
        """After a structural apply the review bundle must reflect the new
        rows immediately — not wait for the next build/patch."""
        import orjson

        h = _export_bundle(built_repo)
        stats_before = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert stats_before["bundle_hash"] == h

        # labels-only decisions keep the structural hash stable, so use a
        # split (always admissible: partitions members exactly) to force a
        # hash change.
        from batho.mcp.community_summaries import load_communities

        rows = load_communities(built_repo / ".batho" / "artifact")
        live = [r for r in rows if r.get("absorbed_into") is None]
        has_children = {
            r.get("parent_id") for r in live if r.get("parent_id") is not None
        }
        leaves = [
            r
            for r in live
            if r.get("community_id") not in has_children
            and len(r.get("member_entity_ids") or []) >= 2
        ]
        assert leaves, "fixture must yield a multi-member leaf community"
        target = max(leaves, key=lambda r: len(r["member_entity_ids"]))
        members = sorted(target["member_entity_ids"])
        half = len(members) // 2
        decisions_path = built_repo / "split.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "based_on_label_input_hash": h,
                    "splits": [
                        {
                            "community_id": target["community_id"],
                            "sub_groups": [members[:half], members[half:]],
                            "evidence": ["test split — distinct member groups"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions_path),
            ]
        )
        out = capsys.readouterr().out
        assert rc == 0, f"split apply failed: {out}"

        stats_after = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert (
            stats_after["bundle_hash"] != h
        ), "bundle hash must be regenerated after a structural apply"
        # the regenerated bundle hash matches what the CLI computes from the
        # post-apply rows — i.e. decisions authored against the NEW bundle
        # validate cleanly, while the old hash is correctly stale.
        from batho.modules.graph.community_decisions import compute_bundle_hash
        from batho.modules.storage.arrow_bundle.bundle import BathoBundle
        from batho.orchestrator.shared import load_graph_from_artifact

        rows_after = load_communities(built_repo / ".batho" / "artifact")
        db = BathoBundle(built_repo)
        rid = db.get_latest_run_id()
        graph, *_ = load_graph_from_artifact(
            db, db.get_run_internal_id(rid), built_repo, include_storage=False
        )
        current = compute_bundle_hash(rows_after, graph)
        assert (
            stats_after["bundle_hash"] == current
        ), "regenerated bundle hash must match the post-apply rows"
        assert current != h

    def test_apply_refreshes_review_md(self, built_repo: Path, capsys):
        """review.md §Community Review must show the post-apply bundle hash."""
        h = _export_bundle(built_repo)
        decisions_path = built_repo / "labels.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "schema": SCHEMA_ID,
                    "based_on_label_input_hash": h,
                    "labels": [
                        {"community_id": 0, "name": "Auth Core", "confidence": "high"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions_path),
            ]
        )
        assert rc == 0
        review = (built_repo / ".batho" / "review" / "review.md").read_text(
            encoding="utf-8"
        )
        assert "## Community Review" in review
        stats = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert (
            stats["bundle_hash"] in review
        ), "review.md must cite the regenerated bundle hash"
