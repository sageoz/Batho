"""Task-55 (Spec 02 ME-3): validation-only decisions + fragment merge tests.

Covers pure preflight of community decision documents and fragment merges:
v2 per-entry drift skips, v1 hash gate parity with apply, structural error
failure, fragment merge parity/ordering/conflicts, and zero-write guarantees.
"""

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
from tests.helpers.community_digest import community_digest_map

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


def _graph():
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


def _rows():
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
        _row(1, "auth_session", ["ext_1", "ext_2", "ext_3"], ["src/extra.py"]),
        _row(2, "bill_1", ["bill_1", "bill_2", "bill_3"], ["app/billing.py"]),
    ]


def _hash() -> str:
    return compute_bundle_hash(_rows(), _graph())


def _digest(cid: int) -> str:
    row = next(r for r in _rows() if r["community_id"] == cid)
    return compute_member_digest(row["member_entity_ids"])


def _v2_label(cid: int, name: str, digest: str | None = None) -> dict:
    entry: dict = {"community_id": cid, "name": name}
    entry["member_digest"] = digest if digest is not None else _digest(cid)
    return entry


class TestValidateDecisionsDocument:
    def test_v2_valid_label_merge_split_and_json_text(self):
        rows = _rows()
        g = _graph()
        doc = {
            "schema": V2,
            "labels": [_v2_label(0, "Auth Core")],
            "merges": [{
                "into": 0,
                "members": [1],
                "evidence": ["both live in src/"],
                "member_digests": [_digest(0), _digest(1)],
            }],
            "splits": [{
                "community_id": 2,
                "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
                "evidence": ["charge vs invoice/refund"],
                "member_digest": _digest(2),
            }],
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
                "merges": [{
                    "into": 0,
                    "members": [2],
                    "evidence": ["gut feel"],
                    "member_digests": [_digest(0), _digest(2)],
                }],
            },
            rows,
            graph=g,
        )
        assert disconnected["valid"] is False
        assert any(
            "merge" in e and "disconnected" in e
            for e in disconnected["errors"]
        )

        bad_split = validate_decisions_document(
            {
                "schema": V2,
                "splits": [{
                    "community_id": 0,
                    "sub_groups": [["auth_1"], ["auth_1", "auth_2"]],
                    "evidence": ["bad partition"],
                    "member_digest": _digest(0),
                }],
            },
            rows,
            graph=g,
        )
        assert bad_split["valid"] is False
        assert any(
            "split" in e and "partition" in e for e in bad_split["errors"]
        )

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
        assert res["drift_entries"] == [{
            "kind": "label",
            "community_id": 1,
            "reason": "membership-drifted",
        }]
        assert res["skipped_entries"] == [{
            "kind": "label",
            "index": 1,
            "reason": "membership-drifted",
        }]
        assert res["counts"] == {"labels": 2, "merges": 0, "splits": 0}

        merge_drift = validate_decisions_document(
            {
                "schema": V2,
                "merges": [{
                    "into": 0,
                    "members": [1],
                    "evidence": ["drift"],
                    "member_digests": [_digest(0), wrong],
                }],
            },
            rows,
            graph=g,
        )
        assert merge_drift["valid"] is True
        assert merge_drift["drift_entries"] == [{
            "kind": "merge",
            "into": 0,
            "reason": "membership-drifted",
        }]
        assert merge_drift["skipped_entries"] == [{
            "kind": "merge",
            "index": 0,
            "reason": "membership-drifted",
        }]

        gone = validate_decisions_document(
            {
                "schema": V2,
                "labels": [_v2_label(99, "Ghost", digest=_digest(1))],
            },
            rows,
            graph=g,
        )
        assert gone["valid"] is True
        assert gone["drift_entries"] == [{
            "kind": "label",
            "community_id": 99,
            "reason": "community-gone",
        }]
        assert gone["skipped_entries"] == [{
            "kind": "label",
            "index": 0,
            "reason": "community-gone",
        }]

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
        assert res["skipped_entries"] == [{
            "kind": "label",
            "index": 1,
            "reason": "unanchored-entry-stale-hash",
        }]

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
            "merges": [{
                "into": 0,
                "members": [2],
                "evidence": ["bridge edge provided via adjacency"],
            }],
        }
        invalid = validate_decisions_document(doc, rows, graph=g)
        assert invalid["valid"] is False
        assert any("disconnected" in e for e in invalid["errors"])

        adjacency: dict[str, dict[str, float]] = {}

        def link(a: str, b: str) -> None:
            adjacency.setdefault(a, {})[b] = 1.0
            adjacency.setdefault(b, {})[a] = 1.0

        for a, b in (
            ("auth_1", "auth_2"), ("auth_2", "auth_3"),
            ("bill_1", "bill_2"), ("bill_2", "bill_3"),
            ("auth_3", "bill_1"),
        ):
            link(a, b)
        valid = validate_decisions_document(
            doc, rows, graph=g, adjacency=adjacency
        )
        assert valid["valid"] is True
        assert valid["errors"] == []

        explicit_empty = validate_decisions_document(
            doc, rows, graph=g, adjacency={}
        )
        assert explicit_empty["valid"] is False


class TestFragmentMergeValidation:
    def test_merge_and_validate_parity_with_merge_decisions(self):
        canonical = {
            "schema": V2,
            "based_on_label_input_hash": _hash(),
            "labels": [_v2_label(0, "Canon")],
        }
        frag_a = ("fragments/labels_01.json", {
            "schema_version": V2,
            "labels": [_v2_label(1, "Frag One")],
        })
        frag_b = ("fragments/mixed_02.json", {
            "schema_version": V2,
            "merges": [{
                "into": 0,
                "members": [1],
                "evidence": ["same src/"],
                "member_digests": [_digest(0), _digest(1)],
            }],
            "splits": [{
                "community_id": 2,
                "sub_groups": [["bill_1"], ["bill_2", "bill_3"]],
                "evidence": ["split billing"],
                "member_digest": _digest(2),
            }],
        })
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
        assert validate_decisions_document(
            res["merged_doc"], _rows(), graph=_graph()
        )["valid"] is True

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
        frag_a = ("fragments/a.json", {
            "schema_version": V2,
            "labels": [{"community_id": 2, "name": "A"}],
        })
        frag_b = ("fragments/b.json", {
            "schema_version": V2,
            "labels": [{"community_id": 1, "name": "B"}],
        })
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
        assert res["conflicts"] == [{
            "identity": "label(community_id=0, name='Dup')",
            "sources": ["decisions.json", "fragments/a.json"],
        }]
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
            "decisions.json", "decisions.json",
        ]

    def test_fragment_errors_are_structured(self):
        bad_entry = merge_and_validate_documents(
            None,
            [("fragments/bad.json", {
                "schema_version": V2,
                "labels": [{"community_id": 1}],
            })],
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
            [("fragments/schema.json", {
                "schema_version": "batho.community_decisions.v99",
                "labels": [],
            })],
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
                    {"community_id": cid, "name": f"label {cid}",
                     "member_digest": digest}
                    for cid, digest in digests.items()
                ],
            },
            rows,
            graph=_graph(),
        )
        assert res["valid"] is True
        assert res["errors"] == []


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


class TestNoWrites:
    def test_validation_only_leaves_repo_state_byte_identical(
        self, built_repo: Path
    ):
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
            "labels": [{
                "community_id": target,
                "name": "Preflight Label",
                "member_digest": digests[target],
            }],
        }
        fragment_doc = {
            "schema_version": V2,
            "labels": [{
                "community_id": target,
                "name": "Fragment Label",
                "member_digest": digests[target],
            }],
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
                "labels": [{
                    "community_id": target,
                    "name": "Old",
                    "member_digest": compute_member_digest(["drifted"]),
                }],
            },
            rows,
        )
        assert drifted["valid"] is True and drifted["warnings"]
        invalid = validate_decisions_document(
            {"schema": "batho.community_decisions.v99"}, rows
        )
        assert invalid["valid"] is False
        merged = merge_and_validate_documents(canonical, [
            ("fragments/pending.json", fragment_doc),
        ])
        assert merged["valid"] is True
        single = merge_and_validate_documents(
            None, [("fragments/pending.json", fragment_doc)]
        )
        assert single["valid"] is True

        after = _snapshot(built_repo, watched)
        assert after == before, "validation-only calls must not write"
        assert pending.exists(), "pending fragment must not be archived"
        assert not (fdir / "applied").exists()
