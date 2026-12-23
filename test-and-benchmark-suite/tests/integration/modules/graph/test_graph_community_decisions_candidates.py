"""tests/integration/modules/graph/test_graph_community_decisions_candidates.py — behaviour-split from tests/integration/modules/graph/test_graph_community_decisions.py."""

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








class TestCandidates:
    def test_kinds_and_determinism(self):
        rows = _rows()
        rows.append(
            {
                "community_id": 3,
                "name": "tiny_pair",
                "entity_count": 2,
                "file_count": 1,
                "top_entities": [],
                "description": "",
                "file_paths": ["z.py"],
                "member_entity_ids": ["z1", "z2"],
                "is_singleton": True,
                "absorbed_into": None,
                "heuristic_label": "",
                "parent_id": None,
                "level": 0,
                "llm_label": None,
                "label_source": None,
                "label_input_hash": None,
                "label_model": None,
            }
        )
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
            {c["a"], c["b"]} == {0, 1} and c["shared_affix"] for c in pairs
        ), f"auth/extra affinity pair missing: {pairs}"

    def _name_rows(self, names):
        def row(cid, name):
            return {
                "community_id": cid,
                "name": name,
                "entity_count": 5,
                "file_count": 1,
                "top_entities": [],
                "description": "",
                "file_paths": ["x.py"],
                "member_entity_ids": [f"m{cid}a", f"m{cid}b"],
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

        return [row(i, n) for i, n in enumerate(names)]

    def test_constructor_affix_pairs_dropped(self):
        """`.__init__` / `.run` / `from_dict` affixes are generic programming
        constructs — not merge evidence."""
        rows = self._name_rows(
            [
                "ArrowGraph.__init__",
                "DependencyIndexer.__init__",
                "PopularPackagesDB.__init__",
            ]
        )
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert not any(
            "init" in c["shared_affix"].lower() for c in pairs
        ), f"constructor affix pairs must be dropped: {pairs}"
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
        assert not any(
            c["kind"] == "oversized_community" for c in cands
        ), "mirror-inflated cohesive unit must not be flagged oversized"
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
        assert any(
            "GraphStore" in c["shared_affix"] for c in pairs
        ), f"specific affix pair missing: {pairs}"

    def test_rare_affixes_rank_before_generic_repo_ones(self):
        """An affix shared by many pairs (repo-generic) must rank below an
        affix unique to one pair (specific evidence)."""
        # three communities sharing prefix `Bundle` → 3 pairs on one affix;
        # one pair sharing the unique affix `GraphStore`.
        rows = self._name_rows(
            [
                "GraphStoreReader",
                "GraphStoreWriter",
                "BundleAlpha",
                "BundleBeta",
                "BundleGamma",
            ]
        )
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert pairs, "expected affinity pairs"
        assert (
            "GraphStore" in pairs[0]["shared_affix"]
        ), f"rarest affix must rank first: {[p['shared_affix'] for p in pairs]}"

    def test_whole_name_duplicate_stopword_emits_candidate(self):
        """e88a33ab770e: two leaf communities with the SAME stopword name
        (`process`, `build`, `run`, ...) are genuine duplicate definitions
        — the generic-affix stoplist targets affix PAIRS (`X.__init__` ≈
        `Y.__init__`), not whole-name identity, the strongest merge signal."""
        rows = self._name_rows(["process", "process"])
        cands = build_candidates(rows, _graph(), min_community_entities=3)
        pairs = [c for c in cands if c["kind"] == "name_affinity_pair"]
        assert any(
            {c["a"], c["b"]} == {0, 1} and c["shared_affix"] == "process" for c in pairs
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
            "GraphStoreReader",
            "GraphStoreWriter",
            "GraphLoader",
            "AuditRunner",
            "AuditRunner",  # whole-name duplicate
            "process",
            "process",  # stopword duplicate (F3)
            "ArrowGraph.__init__",
            "DepIndexer.__init__",
            "storefront_get",
            "storefront_set",
            "x_run",
            "y_run",
            "Bundle.c",
            "Bundle.d",
            "_[abcd]",  # cleans to "" — no pairs
            "ab",
            "abc",  # below _MIN_AFFIX_CHARS
            "standalone",
            "NoRelation",
            "zz",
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
                    naive.append(
                        {
                            "kind": "name_affinity_pair",
                            "a": named[i][0],
                            "b": named[j][0],
                            "shared_affix": affix,
                            "names": [named[i][1], named[j][1]],
                        }
                    )
        counts = Counter(c["shared_affix"] for c in naive)
        naive.sort(
            key=lambda c: (
                counts[c["shared_affix"]],
                c["shared_affix"],
                c["a"],
                c["b"],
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
        rows.append(
            {
                "community_id": 3,
                "name": "tiny_pair",
                "entity_count": 2,
                "file_count": 2,
                "top_entities": [],
                "description": "",
                "file_paths": [
                    "/Users/x/checkout/batho/modules/graph/community.py",
                    "/Users/x/checkout/batho/core/schemas.py",
                ],
                "member_entity_ids": ["z1", "z2"],
                "is_singleton": True,
                "absorbed_into": None,
                "heuristic_label": "",
                "parent_id": None,
                "level": 0,
                "llm_label": None,
                "label_source": None,
                "label_input_hash": None,
                "label_model": None,
            }
        )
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
