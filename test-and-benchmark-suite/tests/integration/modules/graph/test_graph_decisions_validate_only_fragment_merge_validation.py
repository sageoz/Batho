"""tests/integration/modules/graph/test_graph_decisions_validate_only_fragment_merge_validation.py — behaviour-split from tests/integration/modules/graph/test_graph_decisions_validate_only.py."""

from __future__ import annotations

import json

from pathlib import Path

from unittest.mock import MagicMock

import pytest

from batho.modules.agent_layer.decision_fragments import (
    merge_and_validate_documents,
    merge_decisions,
)

from batho.modules.graph.community_decisions import (
    CommunityDecisions,
    apply_decisions,
    compute_bundle_hash,
    compute_member_digest,
    validate_decisions_document,
)

from tests.support.community_digest import community_digest_map
from tests.integration.modules.graph.test_graph_community_decisions import _graph
from tests.integration.modules.graph.test_graph_community_decisions import _hash
from tests.integration.modules.graph.test_graph_community_decisions import _rows
from tests.integration.modules.graph.test_graph_decisions_validate_only import _digest
from tests.integration.modules.graph.test_graph_decisions_validate_only import _snapshot
from tests.integration.modules.graph.test_graph_decisions_validate_only import _v2_label
from tests.integration.modules.graph.test_graph_decisions_validate_only import built_repo

V2 = "batho.community_decisions.v2"

V1 = "batho.community_decisions.v1"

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








class TestFragmentMergeValidation:
    def test_merge_and_validate_parity_with_merge_decisions(self):
        canonical = {
            "schema": V2,
            "based_on_label_input_hash": _hash(),
            "labels": [_v2_label(0, "Canon")],
        }
        frag_a = (
            "fragments/labels_01.json",
            {
                "schema_version": V2,
                "labels": [_v2_label(1, "Frag One")],
            },
        )
        frag_b = (
            "fragments/mixed_02.json",
            {
                "schema_version": V2,
                "merges": [
                    {
                        "into": 0,
                        "members": [1],
                        "evidence": ["same src/"],
                        "member_digests": [_digest(0), _digest(1)],
                    }
                ],
                "splits": [
                    {
                        "community_id": 2,
                        "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
                        "evidence": ["split billing"],
                        "member_digest": _digest(2),
                    }
                ],
            },
        )
        merged_doc, entry_sources, conflicts = merge_decisions(
            canonical, [frag_b, frag_a]
        )
        res = merge_and_validate_documents(canonical, [frag_b, frag_a])
        assert res["valid"] is True
        assert res["errors"] == []
        assert res["warnings"] == []
        assert res["merged_doc"] == merged_doc
        assert res["entry_sources"] == entry_sources
        assert res["conflicts"] == conflicts == []
        assert (
            validate_decisions_document(res["merged_doc"], _rows(), graph=_graph())[
                "valid"
            ]
            is True
        )

    def test_single_fragment_validation_defaults_to_v2(self):
        doc = {
            "schema_version": V2,
            "labels": [{"community_id": 1, "name": "Only"}],
        }
        res = merge_and_validate_documents(
            canonical_doc=None,
            fragment_docs=[("fragments/only.json", doc)],
        )
        assert res["valid"] is True
        assert res["errors"] == []
        assert res["merged_doc"]["schema"] == V2
        assert res["merged_doc"]["labels"] == doc["labels"]
        assert res["entry_sources"] == {
            ("label", 0): "fragments/only.json",
        }
        assert res["conflicts"] == []

    def test_fragment_ordering_determinism(self):
        canonical = None
        frag_a = (
            "fragments/a.json",
            {
                "schema_version": V2,
                "labels": [{"community_id": 2, "name": "A"}],
            },
        )
        frag_b = (
            "fragments/b.json",
            {
                "schema_version": V2,
                "labels": [{"community_id": 1, "name": "B"}],
            },
        )
        forward = merge_and_validate_documents(canonical, [frag_a, frag_b])
        reverse = merge_and_validate_documents(canonical, [frag_b, frag_a])
        assert forward == reverse
        assert [e["name"] for e in forward["merged_doc"]["labels"]] == ["A", "B"]
        assert forward["entry_sources"] == {
            ("label", 0): "fragments/a.json",
            ("label", 1): "fragments/b.json",
        }

    def test_duplicate_identity_conflict_fails_closed(self):
        label = {"community_id": 0, "name": "Dup"}
        canonical = {"schema": V2, "labels": [label]}
        res = merge_and_validate_documents(
            canonical,
            [("fragments/a.json", {"schema_version": V2, "labels": [dict(label)]})],
        )
        assert res["valid"] is False
        assert res["conflicts"] == [
            {
                "identity": "label(community_id=0, name='Dup')",
                "sources": ["decisions.json", "fragments/a.json"],
            }
        ]
        assert len(res["errors"]) == 1
        assert "duplicate decision entry" in res["errors"][0]
        assert "decisions.json" in res["errors"][0]
        assert "fragments/a.json" in res["errors"][0]
        assert len(res["merged_doc"]["labels"]) == 2

        # Duplicates within one source are conflicts too.
        within = merge_and_validate_documents(
            {"schema": V2, "labels": [dict(label), dict(label)]}, []
        )
        assert within["valid"] is False
        assert len(within["conflicts"]) == 1
        assert within["conflicts"][0]["sources"] == [
            "decisions.json",
            "decisions.json",
        ]

    def test_fragment_errors_are_structured(self):
        bad_entry = merge_and_validate_documents(
            None,
            [
                (
                    "fragments/bad.json",
                    {
                        "schema_version": V2,
                        "labels": [{"community_id": 1}],
                    },
                )
            ],
        )
        assert bad_entry["valid"] is False
        assert bad_entry["merged_doc"] is None
        assert bad_entry["entry_sources"] == {}
        assert bad_entry["conflicts"] == []
        assert len(bad_entry["errors"]) == 1
        assert "fragments/bad.json" in bad_entry["errors"][0]
        assert "labels[0]" in bad_entry["errors"][0]

        bad_schema = merge_and_validate_documents(
            None,
            [
                (
                    "fragments/schema.json",
                    {
                        "schema_version": "batho.community_decisions.v99",
                        "labels": [],
                    },
                )
            ],
        )
        assert bad_schema["valid"] is False
        assert "unsupported schema" in bad_schema["errors"][0]

        bad_canonical = merge_and_validate_documents(["not", "a", "dict"], [])
        assert bad_canonical["valid"] is False
        assert any("JSON object" in e for e in bad_canonical["errors"])


class TestCommunityDigestMap:
    def test_digest_map_matches_member_digests(self):
        rows = _rows()
        digests = community_digest_map(rows)
        assert set(digests) == {0, 1, 2}
        for row in rows:
            assert digests[row["community_id"]] == compute_member_digest(
                row["member_entity_ids"]
            )
        res = validate_decisions_document(
            {
                "schema": V2,
                "labels": [
                    {
                        "community_id": cid,
                        "name": f"label {cid}",
                        "member_digest": digest,
                    }
                    for cid, digest in digests.items()
                ],
            },
            rows,
            graph=_graph(),
        )
        assert res["valid"] is True
        assert res["errors"] == []


class TestNoWrites:
    def test_validation_only_leaves_repo_state_byte_identical(self, built_repo: Path):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        artifact = built_repo / ".batho" / "artifact"
        rows = load_communities(artifact)
        live = sorted(
            (r for r in rows if r.get("absorbed_into") is None),
            key=lambda r: r.get("community_id", 0),
        )
        assert live, "built fixture must yield community rows"
        digests = community_digest_map(rows)
        target = live[0]["community_id"]

        canonical = {
            "schema": V2,
            "labels": [
                {
                    "community_id": target,
                    "name": "Preflight Label",
                    "member_digest": digests[target],
                }
            ],
        }
        fragment_doc = {
            "schema_version": V2,
            "labels": [
                {
                    "community_id": target,
                    "name": "Fragment Label",
                    "member_digest": digests[target],
                }
            ],
        }
        fdir = fragments_dir(built_repo)
        fdir.mkdir(parents=True, exist_ok=True)
        pending = fdir / "pending.json"
        pending.write_text(json.dumps(fragment_doc), encoding="utf-8")

        watched = (
            ".batho/agent/decisions",
            ".batho/review",
            ".batho/artifact",
        )
        before = _snapshot(built_repo, watched)

        valid = validate_decisions_document(canonical, rows)
        assert valid["valid"] is True
        drifted = validate_decisions_document(
            {
                "schema": V2,
                "labels": [
                    {
                        "community_id": target,
                        "name": "Old",
                        "member_digest": compute_member_digest(["drifted"]),
                    }
                ],
            },
            rows,
        )
        assert drifted["valid"] is True and drifted["warnings"]
        invalid = validate_decisions_document(
            {"schema": "batho.community_decisions.v99"}, rows
        )
        assert invalid["valid"] is False
        merged = merge_and_validate_documents(
            canonical,
            [
                ("fragments/pending.json", fragment_doc),
            ],
        )
        assert merged["valid"] is True
        single = merge_and_validate_documents(
            None, [("fragments/pending.json", fragment_doc)]
        )
        assert single["valid"] is True

        after = _snapshot(built_repo, watched)
        assert after == before, "validation-only calls must not write"
        assert pending.exists(), "pending fragment must not be archived"
        assert not (fdir / "applied").exists()
