"""Level-2 tests: decision schema, bundle hash, validation, applier, CLI.

Covers TASK_LEVEL2_COMMUNITY_LLM_AGENT_LAYER.md T2.7: schema round-trip,
export determinism, stale-hash rejection, evidence requirement,
connectivity-or-affinity merge admission, exact-partition splits,
full-atomic apply, idempotent re-apply, and the end-to-end CLI flow.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from batho.modules.graph.community_decisions import (
    compute_member_digest,
    SCHEMA_ID,
    CommunityDecisions,
    LabelDecision,
    MergeDecision,
    SplitDecision,
    apply_decisions,
    build_candidates,
    compute_bundle_hash,
)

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


# ----------------------------------------------------------------------
# Module-level fixtures: synthetic graph + rows (fast, precise)
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# Schema (T2.1)
# ----------------------------------------------------------------------


class TestSchema:
    def test_wire_format_alias_round_trip(self):
        d = CommunityDecisions.model_validate({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": "abcdefgh12345678",
            "labels": [{"community_id": 1, "name": "Auth", "confidence": "high"}],
            "merges": [{"into": 2, "members": [3], "evidence": ["shared x"]}],
            "splits": [{"community_id": 4, "sub_groups": [["e1"], ["e2"]],
                        "evidence": ["two roles"]}],
        })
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
            CommunityDecisions.model_validate({
                "schema": "batho.community_decisions.v99",
                "based_on_label_input_hash": "abcdefgh12345678",
            })

    def test_v2_schema_accepted_with_anchors(self):
        d = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "labels": [{"community_id": 1, "name": "X",
                        "member_digest": "deadbeefdeadbeef"}],
        })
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
        labeled = [dict(r, llm_label="Auth Core", label_source="agent:x")
                   for r in rows]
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
            {k: v for k, v in r.items() if k in (
                "community_id", "parent_id", "level", "name",
                "heuristic_label", "absorbed_into", "member_entity_ids",
            )}
            for r in rows
        ]
        table = pa.Table.from_pylist(flat)
        path = tmp_path / "communities.ipc"
        with ipc.new_file(str(path), table.schema) as w:
            w.write_table(table)
        with pa.memory_map(str(path), "r") as src:
            reloaded = ipc.open_file(src).read_all().to_pylist()
        assert compute_bundle_hash(reloaded, _graph()) == h


# ----------------------------------------------------------------------
# Validation + applier (T2.1)
# ----------------------------------------------------------------------


class TestValidation:
    def test_stale_hash_rejected(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash="0000000000000000",
            labels=[LabelDecision(community_id=0, name="Auth Core")],
        )
        new_rows, errors, _ = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
        assert new_rows is None
        assert any("stale_decisions" in e for e in errors)

    def test_missing_community_rejected(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=99, name="Ghost")],
        )
        new_rows, errors, _ = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
        assert new_rows is None
        assert any("does not exist" in e for e in errors)

    def test_disconnected_merge_without_affinity_rejected(self):
        # billing (app/) → auth (src/): no edges, different dirs → reject
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[MergeDecision(into=0, members=[2], evidence=["gut feel"])],
        )
        new_rows, errors, _ = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
        assert new_rows is None
        assert any("disconnected" in e for e in errors)

    def test_affine_merge_same_dir_accepted(self):
        # extra (src/) → auth (src/): disconnected but same parent dir
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[MergeDecision(
                into=0, members=[1],
                evidence=["both live in src/, auth-adjacent audit trail"],
            )],
        )
        new_rows, errors, _ = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
        assert errors == []
        assert new_rows is not None
        by_id = {r["community_id"]: r for r in new_rows}
        assert set(by_id[0]["member_entity_ids"]) == {
            "auth_1", "auth_2", "auth_3", "ext_1", "ext_2", "ext_3",
        }
        assert by_id[1]["absorbed_into"] == 0
        assert by_id[0]["entity_count"] == 6

    def test_connected_merge_accepted(self):
        g = _graph()
        g.relationships.append(_R("auth_3", "ext_1"))  # real coupling
        h = compute_bundle_hash(_rows(), g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[MergeDecision(into=0, members=[1], evidence=["auth_3 calls audit_log"])],
        )
        new_rows, errors, _ = apply_decisions(decisions, _rows(), g, h)
        assert errors == []
        assert new_rows is not None

    def test_split_must_partition_exactly(self):
        base = {"based_on_label_input_hash": _hash()}
        # overlap
        d = CommunityDecisions(**{
            **base,
            "splits": [{"community_id": 0,
                        "sub_groups": [["auth_1", "auth_2"], ["auth_2", "auth_3"]],
                        "evidence": ["x"]}],
        })
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("overlap" in e for e in errors)
        # missing member (auth_3 uncovered)
        d = CommunityDecisions(**{
            **base,
            "splits": [{"community_id": 0,
                        "sub_groups": [["auth_1"], ["auth_2"]], "evidence": ["x"]}],
        })
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("partition" in e for e in errors)

    def test_split_names_length_must_match(self):
        d = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            splits=[SplitDecision(
                community_id=0, sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                evidence=["hashing vs session"],
                names=["Only One Name"],
            )],
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("names length" in e for e in errors)

    def test_full_atomic_mixed_valid_invalid(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(community_id=0, name="Auth Core")],
            merges=[MergeDecision(into=0, members=[2], evidence=["gut feel"])],
        )
        new_rows, errors, _ = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
        assert new_rows is None, "mixed file must be rejected whole"
        assert any("disconnected" in e for e in errors)

    def test_conflicting_merge_and_split_rejected(self):
        d = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[MergeDecision(into=0, members=[1], evidence=["x"])],
            splits=[SplitDecision(
                community_id=1, sub_groups=[["ext_1"], ["ext_2", "ext_3"]],
                evidence=["y"],
            )],
        )
        new_rows, errors, _ = apply_decisions(d, _rows(), _graph(), _hash())
        assert new_rows is None and any("conflicts" in e for e in errors)


class TestApplySemantics:
    def test_label_applies_with_provenance(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            labels=[LabelDecision(
                community_id=0, name="Auth Core", confidence="high",
            )],
        )
        new_rows, errors, stats = apply_decisions(
            decisions, _rows(), _graph(), _hash(), source="claude-code",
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
            splits=[SplitDecision(
                community_id=0,
                sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                evidence=["hashing vs session"],
                names=["Token Hashing", "Session Verify"],
            )],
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
            merges=[MergeDecision(
                into=0, members=[1], evidence=["same src/ dir"],
            )],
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
        rows.append({
            "community_id": 90, "name": "src Parent", "entity_count": 6,
            "file_count": 2, "top_entities": [], "description": "",
            "file_paths": ["src/auth.py", "src/extra.py"],
            "member_entity_ids": ["auth_1", "auth_2", "auth_3",
                                  "ext_1", "ext_2", "ext_3"],
            "is_singleton": False, "absorbed_into": None,
            "heuristic_label": "src Parent", "parent_id": None, "level": 0,
            "llm_label": None, "label_source": None,
            "label_input_hash": None, "label_model": None,
        })
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[MergeDecision(
                into=0, members=[1], evidence=["same src/ dir"],
            )],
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
            "auth_1", "auth_2", "auth_3", "ext_1", "ext_2", "ext_3",
        }

    def test_reject_and_manual_review_verdicts_skipped(self):
        decisions = CommunityDecisions(
            based_on_label_input_hash=_hash(),
            merges=[
                MergeDecision(into=0, members=[1], evidence=["x"],
                              verdict="REJECT"),
                MergeDecision(into=0, members=[2], evidence=["y"],
                              verdict="MANUAL_REVIEW"),
            ],
        )
        new_rows, errors, stats = apply_decisions(
            decisions, _rows(), _graph(), _hash()
        )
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
        live1 = LabelDecision(community_id=0, name="Auth Core",
                              member_digest=self._digest(["auth_1", "auth_2", "auth_3"]))
        live2 = LabelDecision(community_id=2, name="Billing",
                              member_digest=self._digest(["bill_1", "bill_2", "bill_3"]))
        stale = LabelDecision(community_id=1, name="Extra",
                              member_digest=self._digest(["ext_1", "ext_2", "WRONG"]))
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "labels": [live1.model_dump(), live2.model_dump(), stale.model_dump()],
        })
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
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "labels": [{"community_id": 1, "name": "Ghost",
                        "member_digest": self._digest(["ext_1", "ext_2", "ext_3"])}],
        })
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
        anchored = LabelDecision(community_id=0, name="Auth Core",
                                 member_digest=self._digest(["auth_1", "auth_2", "auth_3"]))
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            # correct hash — unanchored entry goes live
            "based_on_label_input_hash": _hash(),
            "labels": [anchored.model_dump(),
                       {"community_id": 2, "name": "Billing"}],
        })
        new_rows, errors, stats = apply_decisions(decisions, rows, g, _hash())
        assert errors == []
        assert stats["applied"] == 2

    def test_unanchored_entry_stale_under_wrong_hash(self):
        rows = _rows()
        g = _graph()
        anchored = LabelDecision(community_id=0, name="Auth Core",
                                 member_digest=self._digest(["auth_1", "auth_2", "auth_3"]))
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "based_on_label_input_hash": _hash(),
            "labels": [anchored.model_dump(),
                       {"community_id": 2, "name": "Billing"}],
        })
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
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "merges": [{"into": 0, "members": [1],
                        "evidence": ["same src/ dir"],
                        "member_digests": anchors}],
        })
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
        decisions = CommunityDecisions.model_validate({
            "schema": "batho.community_decisions.v2",
            "labels": [{"community_id": 0, "name": "X",
                        "member_digest": self._digest(["nope"])}],
        })
        new_rows, errors, stats = apply_decisions(
            decisions, rows, _graph(), "0000000000000000"
        )
        assert errors == []
        assert stats["applied"] == 0
        assert stats.get("noop") == 1


class TestCandidates:
    def test_kinds_and_determinism(self):
        rows = _rows()
        rows.append({
            "community_id": 3, "name": "tiny_pair", "entity_count": 2,
            "file_count": 1, "top_entities": [], "description": "",
            "file_paths": ["z.py"], "member_entity_ids": ["z1", "z2"],
            "is_singleton": True, "absorbed_into": None,
            "heuristic_label": "", "parent_id": None, "level": 0,
            "llm_label": None, "label_source": None,
            "label_input_hash": None, "label_model": None,
        })
        g = _graph()
        c1 = build_candidates(rows, g, min_community_entities=3, max_cluster_size=2)
        c2 = build_candidates(rows, g, min_community_entities=3, max_cluster_size=2)
        assert c1 == c2
        kinds = {c["kind"] for c in c1}
        assert "tiny_community" in kinds
        assert "oversized_community" in kinds  # max_cluster_size=2 → all oversized
        assert "name_affinity_pair" in kinds
        pairs = [c for c in c1 if c["kind"] == "name_affinity_pair"]
        assert any(
            {c["a"], c["b"]} == {0, 1} and c["shared_affix"]
            for c in pairs
        ), f"auth/extra affinity pair missing: {pairs}"

    def _name_rows(self, names):
        def row(cid, name):
            return {
                "community_id": cid, "name": name, "entity_count": 5,
                "file_count": 1, "top_entities": [], "description": "",
                "file_paths": ["x.py"], "member_entity_ids": [f"m{cid}a", f"m{cid}b"],
                "is_singleton": False, "absorbed_into": None,
                "heuristic_label": name, "parent_id": None, "level": 0,
                "llm_label": None, "label_source": None,
                "label_input_hash": None, "label_model": None,
            }
        return [row(i, n) for i, n in enumerate(names)]

    def test_constructor_affix_pairs_dropped(self):
        """`.__init__` / `.run` / `from_dict` affixes are generic programming
        constructs — not merge evidence."""
        rows = self._name_rows([
            "ArrowGraph.__init__", "DependencyIndexer.__init__",
            "PopularPackagesDB.__init__",
        ])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert not any("init" in c["shared_affix"].lower() for c in pairs), (
            f"constructor affix pairs must be dropped: {pairs}"
        )
        # unrelated constructors share ONLY the generic suffix → no pairs at all
        assert pairs == []

    def test_oversized_ignores_comment_mirrors(self):
        """comment_block entities mirror sibling code — a cohesive unit
        inflated past max_cluster_size by docstring mirrors alone is not a
        split candidate; genuine multi-responsibility mass still is."""
        rows = self._name_rows(["ParserFactory"])
        rows[0]["entity_count"] = 60
        rows[0]["member_entity_ids"] = [f"m0_{i}" for i in range(60)]
        g = _graph()
        for i in range(60):
            e = _E(f"m0_{i}", "x.py", f"member{i}")
            # 20 real code entities + 40 comment mirrors
            e.type = "comment_block" if i >= 20 else "function"
            g.entities[f"m0_{i}"] = e
        cands = build_candidates(rows, g, min_community_entities=3, max_cluster_size=50)
        assert not any(c["kind"] == "oversized_community" for c in cands), (
            "mirror-inflated cohesive unit must not be flagged oversized"
        )
        # flip 31 mirrors to code → 51 code entities → genuinely oversized
        for i in range(20, 51):
            g.entities[f"m0_{i}"].type = "function"
        cands = build_candidates(rows, g, min_community_entities=3, max_cluster_size=50)
        over = [c for c in cands if c["kind"] == "oversized_community"]
        assert len(over) == 1
        assert over[0]["entity_count"] == 60
        assert over[0]["code_entity_count"] == 51
        assert over[0]["mirror_entity_count"] == 9

    def test_method_suffix_affix_dropped(self):
        rows = self._name_rows(["GraphLoader.run", "AuditRunner.run"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert pairs == [], f"`.run` pairs must be dropped: {pairs}"

    def test_generic_noun_affix_dropped(self):
        rows = self._name_rows(["AuthService", "BillingService"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert not any(
            c["shared_affix"].lower().strip("._") == "service" for c in pairs
        )

    def test_specific_affix_survives(self):
        rows = self._name_rows(["GraphStoreReader", "GraphStoreWriter"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert any("GraphStore" in c["shared_affix"] for c in pairs), (
            f"specific affix pair missing: {pairs}"
        )

    def test_rare_affixes_rank_before_generic_repo_ones(self):
        """An affix shared by many pairs (repo-generic) must rank below an
        affix unique to one pair (specific evidence)."""
        # three communities sharing prefix `Bundle` → 3 pairs on one affix;
        # one pair sharing the unique affix `GraphStore`.
        rows = self._name_rows([
            "GraphStoreReader", "GraphStoreWriter",
            "BundleAlpha", "BundleBeta", "BundleGamma",
        ])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert pairs, "expected affinity pairs"
        assert "GraphStore" in pairs[0]["shared_affix"], (
            f"rarest affix must rank first: {[p['shared_affix'] for p in pairs]}"
        )

    def test_whole_name_duplicate_stopword_emits_candidate(self):
        """e88a33ab770e: two leaf communities with the SAME stopword name
        (`process`, `build`, `run`, ...) are genuine duplicate definitions
        — the generic-affix stoplist targets affix PAIRS (`X.__init__` ≈
        `Y.__init__`), not whole-name identity, the strongest merge signal."""
        rows = self._name_rows(["process", "process"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert any(
            {c["a"], c["b"]} == {0, 1} and c["shared_affix"] == "process"
            for c in pairs
        ), f"whole-name duplicate must surface as a candidate: {pairs}"
        # control: generic-affix PAIRS on distinct names stay dropped
        rows = self._name_rows(["Alpha.process", "Beta.process"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        assert not any(c["kind"] == "name_affinity_pair" for c in cands)

    def test_bucketed_scan_byte_identical_to_naive_enumeration(self):
        """99f1f3e6ecaf: first/last-char bucketing must produce
        byte-identical affinity output vs the naive all-pairs scan —
        same pairs, same order, same sort/cap — just fewer comparisons."""
        from batho.modules.graph.community_decisions import (
            _MAX_NAME_AFFINITY_CANDIDATES,
            _is_meaningful_affix,
            _shared_affix,
        )
        from batho.modules.graph.community_labels import _clean_name

        names = [
            "GraphStoreReader", "GraphStoreWriter", "GraphLoader",
            "AuditRunner", "AuditRunner",          # whole-name duplicate
            "process", "process",                  # stopword duplicate (F3)
            "ArrowGraph.__init__", "DepIndexer.__init__",
            "storefront_get", "storefront_set",
            "x_run", "y_run", "Bundle.c", "Bundle.d",
            "_[abcd]",                             # cleans to "" — no pairs
            "ab", "abc",                           # below _MIN_AFFIX_CHARS
            "standalone", "NoRelation", "zz",
        ]
        rows = self._name_rows(names)
        got = [
            c
            for c in build_candidates(rows, _graph(), min_community_entities=3)
            if c["kind"] == "name_affinity_pair"
        ]

        # naive reference: the pre-bucketing all-pairs enumeration,
        # identical sort + cap semantics
        named = [
            (r.get("community_id"), _clean_name(r.get("name") or ""))
            for r in sorted(rows, key=lambda r: r.get("community_id", 0))
            if r.get("name")
        ]
        naive: list[dict] = []
        for i in range(len(named)):
            for j in range(i + 1, len(named)):
                affix = _shared_affix(named[i][1], named[j][1])
                if affix and (
                    _is_meaningful_affix(affix) or named[i][1] == named[j][1]
                ):
                    naive.append({
                        "kind": "name_affinity_pair",
                        "a": named[i][0],
                        "b": named[j][0],
                        "shared_affix": affix,
                        "names": [named[i][1], named[j][1]],
                    })
        counts = Counter(c["shared_affix"] for c in naive)
        naive.sort(
            key=lambda c: (
                counts[c["shared_affix"]], c["shared_affix"], c["a"], c["b"],
            )
        )
        assert got == naive[:_MAX_NAME_AFFINITY_CANDIDATES]
        assert got, "synthetic set must actually exercise the scan"

    def test_tiny_row_file_paths_root_normalized(self, monkeypatch):
        """63f145f817d4 (containment half): candidates.jsonl rows must not
        leak absolute checkout paths — same root-relative + tail-truncation
        policy as card dominant_dirs."""
        from batho.core.config import loader

        monkeypatch.setattr(
            loader, "get_active_root", lambda: Path("/Users/x/checkout")
        )
        rows = _rows()
        rows.append({
            "community_id": 3, "name": "tiny_pair", "entity_count": 2,
            "file_count": 2, "top_entities": [], "description": "",
            "file_paths": [
                "/Users/x/checkout/batho/modules/graph/community.py",
                "/Users/x/checkout/batho/core/schemas.py",
            ],
            "member_entity_ids": ["z1", "z2"],
            "is_singleton": True, "absorbed_into": None,
            "heuristic_label": "", "parent_id": None, "level": 0,
            "llm_label": None, "label_source": None,
            "label_input_hash": None, "label_model": None,
        })
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        tiny = [c for c in cands if c["kind"] == "tiny_community"]
        assert tiny, "expected a tiny_community candidate"
        for c in tiny:
            for p in c.get("file_paths") or []:
                assert not p.startswith("/"), f"absolute path leaked: {p}"
        assert tiny[0]["file_paths"] == [
            "modules/graph/community.py",
            "batho/core/schemas.py",
        ]


def test_compute_community_digest_removed():
    """c5e5b48fce76: the spec-B2 level+parent-context digest was dead code
    (zero callers) and deliberately unimplemented in spirit — parent ids
    are detection-order dependent, so member-digest-only is the recorded
    resolution (spec 03 B2/R3 amended + plan deviation list)."""
    import batho.modules.graph.community_decisions as cd

    assert not hasattr(cd, "compute_community_digest")


# ----------------------------------------------------------------------
# CLI end-to-end (build fixture — controlled artifact, no watcher)
# ----------------------------------------------------------------------


def _run_cli(args: list[str]):
    from batho.cli.communities import cmd_communities, register_communities_parser

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="communities_command", required=True)
    register_communities_parser(sub)
    ns = parser.parse_args(args)
    return cmd_communities(ns)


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
            assert "member_digest" in card, f"card missing member_digest: {sorted(card)}"
            row = by_cid.get(card["community_id"])
            assert row is not None
            want = compute_member_digest(row.get("member_entity_ids") or [])
            assert card["member_digest"] == want, (
                f"echoed digest diverges from recomputation for {card['community_id']}"
            )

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
                assert not obj.startswith("/"), (
                    f"absolute path leaked into candidates.jsonl: {obj!r}"
                )
            elif isinstance(obj, list):
                for v in obj:
                    _walk(v)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _walk(v)

        for cand in cands:
            _walk(cand)


class TestCliFlow:
    def test_e2e_apply_and_idempotent_reapply(
        self, built_repo: Path, capsys
    ):
        h = _export_bundle(built_repo)
        decisions_path = built_repo / "decisions.json"
        decisions_path.write_text(json.dumps({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": h,
            "labels": [{"community_id": 0, "name": "Auth Core",
                        "confidence": "high"}],
        }), encoding="utf-8")

        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions_path),
        ])
        assert rc == 0
        out1 = capsys.readouterr().out

        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions_path),
        ])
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
        decisions_path.write_text(json.dumps({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": h,
            "labels": [{"community_id": 1, "name": "Audit Trail"}],
        }), encoding="utf-8")
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            "--dry-run", str(decisions_path),
        ])
        assert rc == 0
        after = load_communities(built_repo / ".batho" / "artifact")
        assert before == after, "dry-run must not write"

    def test_stale_decisions_rejected_by_cli(
        self, built_repo: Path, capsys
    ):
        decisions_path = built_repo / "stale.json"
        decisions_path.write_text(json.dumps({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": "0000000000000000",
            "labels": [{"community_id": 0, "name": "X"}],
        }), encoding="utf-8")
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions_path),
        ])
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
            r for r in live
            if r.get("community_id") not in has_children
            and len(r.get("member_entity_ids") or []) >= 2
        ]
        assert leaves, "fixture must yield a multi-member leaf community"
        target = max(leaves, key=lambda r: len(r["member_entity_ids"]))
        members = sorted(target["member_entity_ids"])
        half = len(members) // 2
        decisions_path = built_repo / "split.json"
        decisions_path.write_text(json.dumps({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": h,
            "splits": [{
                "community_id": target["community_id"],
                "sub_groups": [members[:half], members[half:]],
                "evidence": ["test split — distinct member groups"],
            }],
        }), encoding="utf-8")
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions_path),
        ])
        out = capsys.readouterr().out
        assert rc == 0, f"split apply failed: {out}"

        stats_after = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert stats_after["bundle_hash"] != h, (
            "bundle hash must be regenerated after a structural apply"
        )
        # the regenerated bundle hash matches what the CLI computes from the
        # post-apply rows — i.e. decisions authored against the NEW bundle
        # validate cleanly, while the old hash is correctly stale.
        from batho.modules.graph.community_decisions import compute_bundle_hash
        from batho.orchestrator.plugins_apply import _load_graph_from_artifact
        from batho.modules.storage.arrow_bundle.bundle import BathoBundle

        rows_after = load_communities(built_repo / ".batho" / "artifact")
        db = BathoBundle(built_repo)
        rid = db.get_latest_run_id()
        graph, *_ = _load_graph_from_artifact(
            db, db.get_run_internal_id(rid), built_repo, include_storage=False
        )
        current = compute_bundle_hash(rows_after, graph)
        assert stats_after["bundle_hash"] == current, (
            "regenerated bundle hash must match the post-apply rows"
        )
        assert current != h

    def test_apply_refreshes_review_md(self, built_repo: Path, capsys):
        """review.md §Community Review must show the post-apply bundle hash."""
        h = _export_bundle(built_repo)
        decisions_path = built_repo / "labels.json"
        decisions_path.write_text(json.dumps({
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": h,
            "labels": [{"community_id": 0, "name": "Auth Core",
                        "confidence": "high"}],
        }), encoding="utf-8")
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions_path),
        ])
        assert rc == 0
        review = (built_repo / ".batho" / "review" / "review.md").read_text(
            encoding="utf-8"
        )
        assert "## Community Review" in review
        stats = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert stats["bundle_hash"] in review, (
            "review.md must cite the regenerated bundle hash"
        )


# ----------------------------------------------------------------------
# Regression coverage: row lifecycle, canonical label hashes, coverage
# ----------------------------------------------------------------------


def _hierarchical_rows():
    def row(cid, name, eids, parent=None, level=0):
        return {
            "community_id": cid, "name": name, "entity_count": len(eids),
            "file_count": 1, "top_entities": [], "description": "",
            "file_paths": ["src/auth.py"], "member_entity_ids": list(eids),
            "is_singleton": False, "absorbed_into": None,
            "heuristic_label": name, "parent_id": parent, "level": level,
            "llm_label": None, "label_source": None,
            "label_input_hash": None, "label_model": None,
        }
    return [
        row(90, "auth root", ["auth_1", "auth_2"]),
        row(0, "auth leaf", ["auth_1"], parent=90, level=1),
        row(1, "verify leaf", ["auth_2"], parent=90, level=1),
        row(2, "audit leaf", ["ext_1"]),
    ]


class TestLifecycleValidation:
    def test_merge_into_interior_row_rejected_before_coverage_loss(self):
        rows = _hierarchical_rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[MergeDecision(
                into=90, members=[2], evidence=["same auth file affinity"],
            )],
        )
        new_rows, errors, _ = apply_decisions(decisions, rows, g, h)
        assert new_rows is None
        assert any("interior row" in e for e in errors)

    def test_already_absorbed_member_cannot_be_merged_again(self):
        rows = _rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        first = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[MergeDecision(
                into=0, members=[1], evidence=["same src directory"],
            )],
        )
        merged, errors, _ = apply_decisions(first, rows, g, h)
        assert errors == [] and merged is not None

        h2 = compute_bundle_hash(merged, g)
        second = CommunityDecisions(
            based_on_label_input_hash=h2,
            merges=[MergeDecision(
                into=2, members=[1], evidence=["mistaken re-merge"],
            )],
        )
        new_rows, errors, _ = apply_decisions(second, merged, g, h2)
        assert new_rows is None
        assert any("already absorbed" in e for e in errors)

    def test_absorbed_rows_are_not_review_candidates(self):
        rows = _rows()
        rows[1]["absorbed_into"] = 0
        rows[1]["entity_count"] = 1
        candidates = build_candidates(rows, _graph(), min_community_entities=3)
        assert not any(
            c.get("community_id") == 1 for c in candidates
        )

    def test_non_approve_merge_does_not_conflict_with_split(self):
        rows = _rows()
        g = _graph()
        h = compute_bundle_hash(rows, g)
        decisions = CommunityDecisions(
            based_on_label_input_hash=h,
            merges=[MergeDecision(
                into=0, members=[1], evidence=["rejected candidate"],
                verdict="REJECT",
            )],
            splits=[SplitDecision(
                community_id=0,
                sub_groups=[["auth_1"], ["auth_2", "auth_3"]],
                evidence=["write path versus verification path"],
            )],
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
