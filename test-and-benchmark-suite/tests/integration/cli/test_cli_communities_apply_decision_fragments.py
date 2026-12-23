"""tests/integration/cli/test_cli_communities_apply_decision_fragments.py — behaviour-split from tests/integration/cli/test_cli_communities_apply.py."""

from __future__ import annotations

import argparse

import json

import shutil

from pathlib import Path

import pytest

from batho.modules.graph.community_decisions import (
    SCHEMA_ID,
    compute_member_digest,
)
from tests.integration.cli.test_cli_communities_apply import _bundle_hash
from tests.integration.cli.test_cli_communities_apply import _default_decisions_path
from tests.integration.cli.test_cli_communities_apply import _label_decisions
from tests.integration.cli.test_cli_communities_apply import _label_entry
from tests.integration.cli.test_cli_communities_apply import _live_targets
from tests.integration.cli.test_cli_communities_apply import _run_cli
from tests.integration.cli.test_cli_communities_apply import _write_canonical
from tests.integration.cli.test_cli_communities_apply import _write_decisions
from tests.integration.cli.test_cli_communities_apply import _write_fragment
from tests.integration.cli.test_cli_communities_apply import built_repo
from tests.integration.cli.test_cli_communities_apply import run_communities_apply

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












class TestDecisionFragments:
    """task-25 F5: fragments merge into the canonical document at apply
    time — fail-closed on duplicate identity, deterministic order, archived
    after a successful live apply."""

    @pytest.fixture()
    def fragment_repo(self, built_repo: Path) -> Path:
        """Fresh decisions state per test: no canonical file, no fragments
        (the shared built_repo artifact itself is untouched)."""
        decisions_root = built_repo / ".batho" / "agent" / "decisions"
        shutil.rmtree(decisions_root / "fragments", ignore_errors=True)
        (decisions_root / "decisions.json").unlink(missing_ok=True)
        return built_repo

    def test_canonical_plus_fragments(self, fragment_repo: Path):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_frag1, t_frag2 = _live_targets(root, 3)

        _write_canonical(root, [_label_entry(root, t_canon, "Canon Label")])
        _write_fragment(
            root,
            "labels_01.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "fragment_of": "decisions.json",
                "labels": [_label_entry(root, t_frag1, "Frag One Label")],
            },
        )
        _write_fragment(
            root,
            "labels_02.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, t_frag2, "Frag Two Label")],
            },
        )

        # F1 contract path.
        assert fragments_dir(root) == (
            root / ".batho" / "agent" / "decisions" / "fragments"
        )

        result = run_communities_apply(root)
        assert result.status == "applied", result
        assert result.fragments_merged == 2

        outcomes = result.stats["entry_outcomes"]
        sources = {(o["kind"], o["index"]): o.get("source") for o in outcomes}
        assert sources[("label", 0)] == "decisions.json"
        assert sources[("label", 1)] == "fragments/labels_01.json"
        assert sources[("label", 2)] == "fragments/labels_02.json"

        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[t_canon["community_id"]]["llm_label"] == "Canon Label"
        assert by_id[t_frag1["community_id"]]["llm_label"] == "Frag One Label"
        assert by_id[t_frag2["community_id"]]["llm_label"] == "Frag Two Label"

        # F2.6: fragments archived under applied/<ts>/, never deleted.
        fdir = fragments_dir(root)
        applied_dirs = list((fdir / "applied").iterdir())
        assert len(applied_dirs) == 1
        archived = sorted(p.name for p in applied_dirs[0].iterdir())
        assert archived == ["labels_01.json", "labels_02.json"]
        assert not list(fdir.glob("*.json")), "fragment dir left clean"

    def test_duplicate_identity_aborts(self, fragment_repo: Path):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        rows_before = load_communities(root / ".batho" / "artifact")

        _write_canonical(root, [_label_entry(root, target, "Dup Label")])
        _write_fragment(
            root,
            "labels_01.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, target, "Dup Label")],
            },
        )

        result = run_communities_apply(root)
        assert result.status == "rejected"
        assert result.fragments_merged == 1
        matching = [
            e
            for e in result.errors
            if "decisions.json" in e and "fragments/labels_01.json" in e
        ]
        assert matching, f"error must name BOTH sources: {result['errors']}"
        assert (
            f"label(community_id={target['community_id']}, name='Dup Label')"
            in matching[0]
        )

        # Fail-closed: no writes, no archive.
        assert load_communities(root / ".batho" / "artifact") == rows_before
        assert (fragments_dir(root) / "labels_01.json").exists()
        assert not (fragments_dir(root) / "applied").exists()

    def test_fragment_only_applies(self, fragment_repo: Path):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        _write_fragment(
            root,
            "labels_only.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, target, "Frag Only Label")],
            },
        )
        assert not _default_decisions_path(root).exists()

        result = run_communities_apply(root)
        assert result.status == "applied", result
        assert result.fragments_merged == 1
        outcomes = result.stats["entry_outcomes"]
        assert outcomes[0]["source"] == "fragments/labels_only.json"

        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[target["community_id"]]["llm_label"] == "Frag Only Label"
        fdir = fragments_dir(root)
        assert not list(fdir.glob("*.json"))
        assert (fdir / "applied").is_dir()

    def test_invalid_entry_names_fragment(self, fragment_repo: Path):
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        _write_fragment(
            root,
            "bad.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [
                    _label_entry(root, target, "Good Entry"),
                    {"community_id": target["community_id"]},  # missing name
                ],
            },
        )

        result = run_communities_apply(root)
        assert result.status == "invalid_decisions"
        error = result.error
        assert "fragments/bad.json" in error, error
        assert "labels[1]" in error, error

        # Nothing applied, nothing archived.
        assert (fragments_dir(root) / "bad.json").exists()
        assert not (fragments_dir(root) / "applied").exists()

    def test_reapply_idempotent(self, fragment_repo: Path):
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_frag = _live_targets(root, 2)
        _write_canonical(root, [_label_entry(root, t_canon, "Idem Canon")])
        _write_fragment(
            root,
            "labels_idem.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, t_frag, "Idem Frag")],
            },
        )

        first = run_communities_apply(root)
        assert first.status == "applied", first
        assert first.fragments_merged == 1
        fdir = fragments_dir(root)
        assert not list(fdir.glob("*.json")), "fragments archived after apply"

        second = run_communities_apply(root)
        assert second.status == "noop", second
        assert second.fragments_merged == 0, "archived fragments re-read"
        outcomes = second.stats["entry_outcomes"]
        assert [o["outcome"] for o in outcomes] == ["already_applied"]
        assert second.stats["already_applied"] == 1
        assert not list(fdir.glob("*.json"))

    def test_dry_run_reports_counts(self, fragment_repo: Path):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal_path
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_f1, t_f2 = _live_targets(root, 3)
        _write_canonical(root, [_label_entry(root, t_canon, "Dry Canon")])
        _write_fragment(
            root,
            "labels_01.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, t_f1, "Dry Frag One")],
            },
        )
        _write_fragment(
            root,
            "labels_02.json",
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [_label_entry(root, t_f2, "Dry Frag Two")],
            },
        )

        artifact = root / ".batho" / "artifact"
        rows_before = load_communities(artifact)
        journal = journal_path(root)
        journal_before = journal.read_bytes() if journal.exists() else None

        result = run_communities_apply(root, dry_run=True)
        assert result.status == "dry_run"
        assert result.fragments_merged == 2
        assert result.fragment_counts == {
            "fragments/labels_01.json": 1,
            "fragments/labels_02.json": 1,
        }
        assert result.fragment_conflicts == []

        # No writes, no archive.
        assert load_communities(artifact) == rows_before
        journal_after = journal.read_bytes() if journal.exists() else None
        assert journal_after == journal_before
        fdir = fragments_dir(root)
        assert len(list(fdir.glob("*.json"))) == 2
        assert not (fdir / "applied").exists()

    def test_no_fragments_unchanged(self, fragment_repo: Path):
        from batho.mcp.community_summaries import load_communities

        root = fragment_repo
        # No canonical + no fragments ⇒ today's no_decisions_file shape.
        result = run_communities_apply(root)
        assert result.status == "no_decisions_file"
        assert result.decisions_path == str(_default_decisions_path(root))
        assert result.fragments_merged == 0

        target = _live_targets(root, 1)[0]
        _write_canonical(root, [_label_entry(root, target, "Legacy Label")])
        result = run_communities_apply(root)
        assert result.status == "applied"
        assert result.fragments_merged == 0
        outcomes = result.stats["entry_outcomes"]
        assert all(
            "source" not in o for o in outcomes
        ), "no-fragment outcomes must stay byte-identical (no source key)"
        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[target["community_id"]]["llm_label"] == "Legacy Label"
        # A fragment-free apply does not create the fragments dir.
        assert not (root / ".batho" / "agent" / "decisions" / "fragments").exists()


def test_document_deterministic():
    """task-25 F5.6: same fragments ⇒ byte-identical merged document,
    regardless of the order the caller passes them in."""
    from batho.modules.agent_layer.decision_fragments import merge_decisions

    canonical = {
        "schema": "batho.community_decisions.v2",
        "labels": [
            {"community_id": 1, "name": "A", "member_digest": "0123456789abcdef"}
        ],
    }
    frag_a = (
        "fragments/labels_01.json",
        {
            "schema_version": "batho.community_decisions.v2",
            "labels": [
                {"community_id": 2, "name": "B", "member_digest": "0123456789abcdef"}
            ],
        },
    )
    frag_b = (
        "fragments/labels_02.json",
        {
            "schema_version": "batho.community_decisions.v2",
            "merges": [
                {
                    "into": 2,
                    "members": [3],
                    "evidence": ["shared file affinity"],
                    "member_digests": ["0123456789abcdef"],
                }
            ],
        },
    )

    unsorted_input = merge_decisions(canonical, [frag_b, frag_a])
    sorted_input = merge_decisions(canonical, [frag_a, frag_b])
    assert json.dumps(unsorted_input[0], sort_keys=True) == json.dumps(
        sorted_input[0], sort_keys=True
    )
    assert unsorted_input[1] == sorted_input[1]
    assert unsorted_input[2] == sorted_input[2] == []
    # Canonical entries first, then fragments in sorted-filename order.
    assert [e["name"] for e in unsorted_input[0]["labels"]] == ["A", "B"]
    assert unsorted_input[1] == {
        ("label", 0): "decisions.json",
        ("label", 1): "fragments/labels_01.json",
        ("merge", 0): "fragments/labels_02.json",
    }
