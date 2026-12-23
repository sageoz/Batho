"""tests/integration/modules/graph/test_graph_community_decisions.py — behaviour-split from tests/integration/modules/graph/test_graph_community_decisions.py."""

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
        _R("auth_1", "auth_2"),
        _R("auth_2", "auth_3"),
        _R("ext_1", "ext_2"),
        _R("ext_2", "ext_3"),
        _R("bill_1", "bill_2"),
        _R("bill_2", "bill_3"),
    ]
    g.degree_by_endpoint = lambda eid: 2
    return g

def _rows():
    def _row(cid, name, eids, files):
        return {
            "community_id": cid,
            "name": name,
            "entity_count": len(eids),
            "file_count": len(files),
            "top_entities": [eids[0]],
            "description": "d",
            "file_paths": files,
            "member_entity_ids": list(eids),
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": name,
            "parent_id": None,
            "level": 0,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        }

    return [
        _row(0, "auth_handler", ["auth_1", "auth_2", "auth_3"], ["src/auth.py"]),
        _row(1, "auth_session", ["ext_1", "ext_2", "ext_3"], ["src/extra.py"]),
        _row(2, "bill_1", ["bill_1", "bill_2", "bill_3"], ["app/billing.py"]),
    ]

def _hash() -> str:
    return compute_bundle_hash(_rows(), _graph())


@pytest.fixture(scope="module")
def built_repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("decisions_repo")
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

def _export_bundle(root: Path) -> str:
    """Regenerate the review bundle via the enrich module (the former
    `batho communities export-review` CLI path)."""
    from batho.modules.enrich.community_review import (
        build_community_review_bundle,
    )

    summary = build_community_review_bundle(root)
    assert summary is not None, "review bundle missing — build fixture first"
    return summary["bundle_hash"]

def _hierarchical_rows():
    def row(cid, name, eids, parent=None, level=0):
        return {
            "community_id": cid,
            "name": name,
            "entity_count": len(eids),
            "file_count": 1,
            "top_entities": [],
            "description": "",
            "file_paths": ["src/auth.py"],
            "member_entity_ids": list(eids),
            "is_singleton": False,
            "absorbed_into": None,
            "heuristic_label": name,
            "parent_id": parent,
            "level": level,
            "llm_label": None,
            "label_source": None,
            "label_input_hash": None,
            "label_model": None,
        }

    return [
        row(90, "auth root", ["auth_1", "auth_2"]),
        row(0, "auth leaf", ["auth_1"], parent=90, level=1),
        row(1, "verify leaf", ["auth_2"], parent=90, level=1),
        row(2, "audit leaf", ["ext_1"]),
    ]

class TestSchema:
    def test_wire_format_alias_round_trip(self):
        d = CommunityDecisions.model_validate(
            {
                "schema": SCHEMA_ID,
                "based_on_label_input_hash": "abcdefgh12345678",
                "labels": [{"community_id": 1, "name": "Auth", "confidence": "high"}],
                "merges": [{"into": 2, "members": [3], "evidence": ["shared x"]}],
                "splits": [
                    {
                        "community_id": 4,
                        "sub_groups": [["e1"], ["e2"]],
                        "evidence": ["two roles"],
                    }
                ],
            }
        )
        out = json.loads(d.model_dump_json(by_alias=True))
        assert out["schema"] == SCHEMA_ID
        assert out["labels"][0]["name"] == "Auth"

    def test_evidence_required(self):
        with pytest.raises(ValidationError):
            MergeDecision(into=2, members=[3], evidence=[""])
        with pytest.raises(ValidationError):
            SplitDecision(community_id=4, sub_groups=[[1], [2]], evidence=["  "])
        MergeDecision(into=2, members=[3], evidence=["shared symbol x"])  # OK

    def test_schema_id_literal_enforced(self):
        with pytest.raises(ValidationError):
            CommunityDecisions.model_validate(
                {
                    "schema": "batho.community_decisions.v99",
                    "based_on_label_input_hash": "abcdefgh12345678",
                }
            )

    def test_v2_schema_accepted_with_anchors(self):
        d = CommunityDecisions.model_validate(
            {
                "schema": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": 1,
                        "name": "X",
                        "member_digest": "deadbeefdeadbeef",
                    }
                ],
            }
        )
        assert d.is_v2()
        assert d.all_entries_anchored()
        assert d.based_on_label_input_hash is None


class TestBundleHash:
    def test_stable_and_label_state_excluded(self):
        rows = _rows()
        g = _graph()
        h1 = compute_bundle_hash(rows, g)
        h2 = compute_bundle_hash(rows, g)
        assert h1 == h2
        # agent label state must NOT move the hash (idempotent re-apply)
        labeled = [dict(r, llm_label="Auth Core", label_source="agent:x") for r in rows]
        assert compute_bundle_hash(labeled, g) == h1

    def test_changes_with_structure(self):
        rows = _rows()
        g = _graph()
        h1 = compute_bundle_hash(rows, g)
        rows[0]["member_entity_ids"] = rows[0]["member_entity_ids"] + ["ext_1"]
        assert compute_bundle_hash(rows, g) != h1

    def test_graph_independent(self):
        """Regression: the digest must not read graph state. The in-memory
        post-build graph and the hollow reconstruction diverge (derived
        edges, stub endpoint rewrites, degree ordering), so a graph-reading
        hash never matched across the write→reload boundary on real
        artifacts and every decisions file was rejected as stale."""
        rows = _rows()
        h = compute_bundle_hash(rows, _graph())

        class _EmptyGraph:
            entities: dict = {}
            relationships: list = []

            def degree_by_endpoint(self, eid):
                return 0

        assert compute_bundle_hash(rows, _EmptyGraph()) == h
        assert compute_bundle_hash(rows, None) == h

    def test_member_order_and_machine_paths_irrelevant(self):
        """Membership is a set, and absolute file paths are machine-dependent
        cache — neither may move the structural digest."""
        rows = _rows()
        h = compute_bundle_hash(rows, _graph())
        reordered = []
        for r in rows:
            rc = dict(r)
            rc["member_entity_ids"] = list(reversed(rc["member_entity_ids"]))
            rc["file_paths"] = ["/other/checkout/" + p for p in rc["file_paths"]]
            reordered.append(rc)
        assert compute_bundle_hash(reordered, _graph()) == h

    def test_ipc_round_trip_stable(self, tmp_path):
        """Rows round-trip byte-perfectly through Arrow — pin the contract
        the digest's cross-path consistency relies on."""
        import pyarrow as pa
        import pyarrow.ipc as ipc

        rows = _rows()
        h = compute_bundle_hash(rows, _graph())
        flat = [
            {
                k: v
                for k, v in r.items()
                if k
                in (
                    "community_id",
                    "parent_id",
                    "level",
                    "name",
                    "heuristic_label",
                    "absorbed_into",
                    "member_entity_ids",
                )
            }
            for r in rows
        ]
        table = pa.Table.from_pylist(flat)
        path = tmp_path / "communities.ipc"
        with ipc.new_file(str(path), table.schema) as w:
            w.write_table(table)
        with pa.memory_map(str(path), "r") as src:
            reloaded = ipc.open_file(src).read_all().to_pylist()
        assert compute_bundle_hash(reloaded, _graph()) == h


class TestValidation:
    def test_stale_hash_rejected(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash="0000000000000000",
            labels=[LabelDecision(community_id=0, name="Auth Core")],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert new_rows is None
        assert any("stale_decisions" in e for e in errors)

    def test_missing_community_rejected(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=99, name="Ghost")],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert new_rows is None
        assert any("does not exist" in e for e in errors)

    def test_disconnected_merge_without_affinity_rejected(self):
        # billing (app/) → auth (src/): no edges, different dirs → reject
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[MergeDecision(into=0, members=[2], evidence=["gut feel"])],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert new_rows is None
        assert any("disconnected" in e for e in errors)

    def test_affine_merge_same_dir_accepted(self):
        # extra (src/) → auth (src/): disconnected but same parent dir
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[
                MergeDecision(
                    into=0,
                    members=[1],
                    evidence=["both live in src/, auth-adjacent audit trail"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert errors == []
        assert new_rows is not None
        by_id = {r["community_id"]: r for r in new_rows}
        assert set(by_id[0]["member_entity_ids"]) == {
            "auth_1",
            "auth_2",
            "auth_3",
            "ext_1",
            "ext_2",
            "ext_3",
        }
        assert by_id[1]["absorbed_into"] == 0
        assert by_id[0]["entity_count"] == 6

    def test_connected_merge_accepted(self):
        g = _graph()
        g.relationships.append(_R("auth_3", "ext_1"))  # real coupling
        h = compute_bundle_hash(_rows(), g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[
                MergeDecision(into=0, members=[1], evidence=["auth_3 calls audit_log"])
            ],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), g, h)
        assert errors == []
        assert new_rows is not None

    def test_split_must_partition_exactly(self):
        base = {"based_on_label_input_hash": _hash()}
        # overlap
        d = CommunityDecisions(
            **{
                **base,
                "splits": [
                    {
                        "community_id": 0,
                        "sub_groups": [["auth_1", "auth_2"], ["auth_2", "auth_3"]],
                        "evidence": ["x"],
                    }
                ],
            }
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("overlap" in e for e in errors)
        # missing member (auth_3 uncovered)
        d = CommunityDecisions(
            **{
                **base,
                "splits": [
                    {
                        "community_id": 0,
                        "sub_groups": [["auth_1"], ["auth_2"]],
                        "evidence": ["x"],
                    }
                ],
            }
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("partition" in e for e in errors)

    def test_split_names_length_must_match(self):
        d = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            splits=[
                SplitDecision(
                    community_id=0,
                    sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                    evidence=["hashing vs session"],
                    names=["Only One Name"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("names length" in e for e in errors)

    def test_full_atomic_mixed_valid_invalid(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=0, name="Auth Core")],
            merges=[MergeDecision(into=0, members=[2], evidence=["gut feel"])],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), _graph(), _hash())
        assert new_rows is None, "mixed file must be rejected whole"
        assert any("disconnected" in e for e in errors)

    def test_conflicting_merge_and_split_rejected(self):
        d = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[MergeDecision(into=0, members=[1], evidence=["x"])],
            splits=[
                SplitDecision(
                    community_id=1,
                    sub_groups=[["ext_1"], ["ext_2", "ext_3"]],
                    evidence=["y"],
                )
            ],
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("conflicts" in e for e in errors)
