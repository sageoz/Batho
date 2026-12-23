"""tests/integration/modules/graph/test_graph_decisions_validate_only.py — behaviour-split from tests/integration/modules/graph/test_graph_decisions_validate_only.py."""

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




def _digest(cid: int) -> str:
    row = next(r for r in _rows() if r["community_id"] == cid)
    return compute_member_digest(row["member_entity_ids"])

def _v2_label(cid: int, name: str, digest: str | None = None) -> dict:
    entry: dict = {"community_id": cid, "name": name}
    entry["member_digest"] = digest if digest is not None else _digest(cid)
    return entry

@pytest.fixture(scope="module")
def built_repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("validate_only_repo")
    (root / "batho.yaml").write_text(
        "paths:\n  artifact_dir: .batho/artifact\n", encoding="utf-8"
    )
    for name, content in FIXTURE_FILES.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    from batho.orchestrator.build import BuildOptions, run_build

    res = run_build(BuildOptions(root=root))
    assert res.success, f"fixture build failed: {res.warnings}"
    return root

def _snapshot(root: Path, rel_dirs: tuple[str, ...]) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for rel in rel_dirs:
        base = root / rel
        if not base.exists():
            snap[f"{rel}/<absent>"] = b""
            continue
        for path in sorted(base.rglob("*")):
            key = str(path.relative_to(root))
            if path.is_dir():
                snap[key + "/"] = b""
            elif path.is_file():
                snap[key] = path.read_bytes()
    return snap

class TestValidateDecisionsDocument:
    def test_v2_valid_label_merge_split_and_json_text(self):
        rows = _rows()
        g = _graph()
        doc = {
            "schema": V2,
            "labels": [_v2_label(0, "Auth Core")],
            "merges": [
                {
                    "into": 0,
                    "members": [1],
                    "evidence": ["both live in src/"],
                    "member_digests": [_digest(0), _digest(1)],
                }
            ],
            "splits": [
                {
                    "community_id": 2,
                    "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
                    "evidence": ["charge vs invoice/refund"],
                    "member_digest": _digest(2),
                }
            ],
        }
        res = validate_decisions_document(doc, rows, graph=g)
        assert res["valid"] is True
        assert res["errors"] == []
        assert res["warnings"] == []
        assert res["schema"] == V2
        assert res["counts"] == {"labels": 1, "merges": 1, "splits": 1}
        assert res["drift_entries"] == []
        assert res["skipped_entries"] == []

        from_text = validate_decisions_document(
            json.dumps(doc), rows, graph=g, source_name="decisions.json"
        )
        assert from_text == res
        # Determinism: identical input ⇒ identical result.
        assert validate_decisions_document(doc, rows, graph=g) == res

    def test_invalid_schema_and_malformed_documents(self):
        rows = _rows()
        res = validate_decisions_document(
            {"schema": "batho.community_decisions.v99", "labels": []}, rows
        )
        assert res["valid"] is False
        assert res["schema"] == "batho.community_decisions.v99"
        assert any("invalid decisions schema" in e for e in res["errors"])
        assert res["counts"] == {"labels": 0, "merges": 0, "splits": 0}

        bad_json = validate_decisions_document("{not json", rows)
        assert bad_json["valid"] is False
        assert bad_json["schema"] is None
        assert any("invalid JSON" in e for e in bad_json["errors"])

        not_object = validate_decisions_document("[]", rows)
        assert not_object["valid"] is False
        assert any("JSON object" in e for e in not_object["errors"])

        bad_entry = validate_decisions_document(
            {
                "schema": V1,
                "based_on_label_input_hash": _hash(),
                "labels": [{"community_id": 0}],
            },
            rows,
        )
        assert bad_entry["valid"] is False
        assert any("labels.0" in e for e in bad_entry["errors"])

    def test_unknown_community_duplicate_label_and_structural_errors(self):
        rows = _rows()
        g = _graph()
        h = _hash()

        unknown = validate_decisions_document(
            {
                "schema": V2,
                "based_on_label_input_hash": h,
                "labels": [
                    _v2_label(0, "Auth Core"),
                    {"community_id": 99, "name": "Ghost"},
                ],
            },
            rows,
            graph=g,
        )
        assert unknown["valid"] is False
        assert any(
            "label" in e and "community_id 99 does not exist" in e
            for e in unknown["errors"]
        )

        dup = validate_decisions_document(
            {
                "schema": V2,
                "labels": [_v2_label(0, "A"), _v2_label(0, "B")],
            },
            rows,
            graph=g,
        )
        assert dup["valid"] is False
        assert any("duplicate community_id 0" in e for e in dup["errors"])

        disconnected = validate_decisions_document(
            {
                "schema": V2,
                "merges": [
                    {
                        "into": 0,
                        "members": [2],
                        "evidence": ["gut feel"],
                        "member_digests": [_digest(0), _digest(2)],
                    }
                ],
            },
            rows,
            graph=g,
        )
        assert disconnected["valid"] is False
        assert any("merge" in e and "disconnected" in e for e in disconnected["errors"])

        bad_split = validate_decisions_document(
            {
                "schema": V2,
                "splits": [
                    {
                        "community_id": 0,
                        "sub_groups": [["auth_1"], ["auth_1", "auth_2"]],
                        "evidence": ["bad partition"],
                        "member_digest": _digest(0),
                    }
                ],
            },
            rows,
            graph=g,
        )
        assert bad_split["valid"] is False
        assert any("split" in e and "partition" in e for e in bad_split["errors"])

    def test_v2_drifted_anchors_warn_and_skip_without_failing_siblings(self):
        rows = _rows()
        g = _graph()
        wrong = compute_member_digest(["nope"])
        doc = {
            "schema": V2,
            "labels": [
                _v2_label(0, "Auth Core"),
                _v2_label(1, "Extra", digest=wrong),
            ],
        }
        res = validate_decisions_document(doc, rows, graph=g)
        assert res["valid"] is True
        assert res["errors"] == []
        assert len(res["warnings"]) == 1
        assert "label[1]" in res["warnings"][0]
        assert res["drift_entries"] == [
            {
                "kind": "label",
                "community_id": 1,
                "reason": "membership-drifted",
            }
        ]
        assert res["skipped_entries"] == [
            {
                "kind": "label",
                "index": 1,
                "reason": "membership-drifted",
            }
        ]
        assert res["counts"] == {"labels": 2, "merges": 0, "splits": 0}

        merge_drift = validate_decisions_document(
            {
                "schema": V2,
                "merges": [
                    {
                        "into": 0,
                        "members": [1],
                        "evidence": ["drift"],
                        "member_digests": [_digest(0), wrong],
                    }
                ],
            },
            rows,
            graph=g,
        )
        assert merge_drift["valid"] is True
        assert merge_drift["drift_entries"] == [
            {
                "kind": "merge",
                "into": 0,
                "reason": "membership-drifted",
            }
        ]
        assert merge_drift["skipped_entries"] == [
            {
                "kind": "merge",
                "index": 0,
                "reason": "membership-drifted",
            }
        ]

        gone = validate_decisions_document(
            {
                "schema": V2,
                "labels": [_v2_label(99, "Ghost", digest=_digest(1))],
            },
            rows,
            graph=g,
        )
        assert gone["valid"] is True
        assert gone["drift_entries"] == [
            {
                "kind": "label",
                "community_id": 99,
                "reason": "community-gone",
            }
        ]
        assert gone["skipped_entries"] == [
            {
                "kind": "label",
                "index": 0,
                "reason": "community-gone",
            }
        ]

    def test_v2_unanchored_entry_uses_global_hash_gate(self):
        rows = _rows()
        g = _graph()
        stale_doc = {
            "schema": V2,
            "based_on_label_input_hash": "ffffffffffffffff",
            "labels": [
                _v2_label(0, "Auth Core"),
                {"community_id": 2, "name": "Billing"},
            ],
        }
        res = validate_decisions_document(stale_doc, rows, graph=g)
        assert res["valid"] is True
        assert res["errors"] == []
        assert res["skipped_entries"] == [
            {
                "kind": "label",
                "index": 1,
                "reason": "unanchored-entry-stale-hash",
            }
        ]

        live_doc = {**stale_doc, "based_on_label_input_hash": _hash()}
        live = validate_decisions_document(live_doc, rows, graph=g)
        assert live["valid"] is True
        assert live["skipped_entries"] == []
        assert live["warnings"] == []

    def test_v1_hash_mismatch_matches_apply_semantics(self):
        rows = _rows()
        g = _graph()
        doc = {
            "schema": V1,
            "based_on_label_input_hash": "0000000000000000",
            "labels": [{"community_id": 0, "name": "Auth Core"}],
        }
        decisions = CommunityDecisions.model_validate(doc)
        _, apply_errors, _ = apply_decisions(decisions, rows, g, _hash())
        res = validate_decisions_document(doc, rows, graph=g)
        assert res["valid"] is False
        assert res["errors"] == apply_errors
        assert any("stale_decisions" in e for e in res["errors"])

        ok_doc = {**doc, "based_on_label_input_hash": _hash()}
        ok = validate_decisions_document(ok_doc, rows, graph=g)
        assert ok["valid"] is True
        assert ok["errors"] == []

    def test_v1_already_applied_bypasses_hash_gate(self):
        rows = _rows()
        rows[0]["llm_label"] = "Auth Core"
        g = _graph()
        doc = {
            "schema": V1,
            "based_on_label_input_hash": "0000000000000000",
            "labels": [{"community_id": 0, "name": "Auth Core"}],
        }
        decisions = CommunityDecisions.model_validate(doc)
        _, apply_errors, stats = apply_decisions(decisions, rows, g, _hash())
        assert apply_errors == [] and stats.get("noop") == 1
        res = validate_decisions_document(doc, rows, graph=g)
        assert res["valid"] is True
        assert res["errors"] == []

    def test_adjacency_override_controls_merge_connectivity(self):
        rows = _rows()
        g = _graph()
        doc = {
            "schema": V1,
            "based_on_label_input_hash": _hash(),
            "merges": [
                {
                    "into": 0,
                    "members": [2],
                    "evidence": ["bridge edge provided via adjacency"],
                }
            ],
        }
        invalid = validate_decisions_document(doc, rows, graph=g)
        assert invalid["valid"] is False
        assert any("disconnected" in e for e in invalid["errors"])

        adjacency: dict[str, dict[str, float]] = {}

        def link(a: str, b: str) -> None:
            adjacency.setdefault(a, {})[b] = 1.0
            adjacency.setdefault(b, {})[a] = 1.0

        for a, b in (
            ("auth_1", "auth_2"),
            ("auth_2", "auth_3"),
            ("bill_1", "bill_2"),
            ("bill_2", "bill_3"),
            ("auth_3", "bill_1"),
        ):
            link(a, b)
        valid = validate_decisions_document(doc, rows, graph=g, adjacency=adjacency)
        assert valid["valid"] is True
        assert valid["errors"] == []

        explicit_empty = validate_decisions_document(doc, rows, graph=g, adjacency={})
        assert explicit_empty["valid"] is False
