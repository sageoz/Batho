"""tests/integration/cli/test_cli_enrich_modules.py — behaviour-split from tests/integration/cli/test_cli_enrich_modules.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.enrich import (
    build_gap_report,
    build_score_report,
    fixture_gate,
)

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from tests.support.cli_enrich_helpers import emit_telemetry

def _seed_multi_artifact(
    root: Path, n_files: int = 5, ents_per_file: int = 4
) -> BathoBundle:
    """Artifact with N source entities + 1 noise-dir entity + 1 unresolved stub."""
    db = BathoBundle(root)
    internal = db.create_run("r1", root_path=str(root))
    writer = db._writers[internal]
    file_id = 0
    for i in range(n_files):
        file_id += 1
        fp = f"app/f{i}.py"
        db.upsert_file_tracking(
            [
                {
                    "file_path": fp,
                    "content_hash": f"h{i}",
                    "mtime_ns": 1,
                    "inode": None,
                    "size": 10,
                    "is_indexed": True,
                    "last_run_id": "r1",
                }
            ]
        )
        agent_ents, storage_ents = [], []
        for j in range(ents_per_file):
            eid = f"{root}/{fp}::func{j}"
            agent_ents.append(
                {
                    "id": eid,
                    "name": f"func{j}",
                    "type": "FUNCTION",
                    "file": str(root / fp),
                    "start_line": j * 5 + 1,
                    "end_line": j * 5 + 4,
                    "signature": f"def func{j}():",
                    "is_exported": True,
                    "fqn": f"f{i}.func{j}",
                    "metadata": {},
                }
            )
            storage_ents.append(
                {
                    "id": eid,
                    "raw_content": f"def func{j}():\n    pass\n",
                    "syntax_glue": {
                        "leading_whitespace": "",
                        "trailing_whitespace": "",
                    },
                    "ast_node_type": "function_definition",
                    "start_byte": j * 20,
                    "end_byte": j * 20 + 19,
                }
            )
        writer.write_file_artifact(
            file_id,
            agent={"entities": agent_ents},
            storage={"entities": storage_ents},
            rels=[],
            content_hash=f"h{i}",
        )
    # noise-dir file + unresolved stub
    file_id += 1
    db.upsert_file_tracking(
        [
            {
                "file_path": "node_modules/pkg/index.js",
                "content_hash": "hn",
                "mtime_ns": 1,
                "inode": None,
                "size": 10,
                "is_indexed": True,
                "last_run_id": "r1",
            }
        ]
    )
    writer.write_file_artifact(
        file_id,
        agent={
            "entities": [
                {
                    "id": f"{root}/node_modules/pkg/index.js::dep",
                    "name": "dep",
                    "type": "FUNCTION",
                    "file": str(root / "node_modules/pkg/index.js"),
                    "start_line": 1,
                    "end_line": 2,
                    "signature": "function dep()",
                    "is_exported": True,
                    "fqn": "pkg.dep",
                    "metadata": {},
                },
                {
                    "id": "unresolved:foo::bar",
                    "name": "bar",
                    "type": "EXTERNAL_SYMBOL",
                    "file": "",
                    "start_line": 0,
                    "end_line": 0,
                    "signature": None,
                    "is_exported": False,
                    "fqn": "foo.bar",
                    "metadata": {"stub_resolution_state": "pending"},
                },
            ]
        },
        storage={"entities": []},
        rels=[],
        content_hash="hn",
    )
    db.complete_run("r1", entity_count=n_files * ents_per_file + 2, file_count=file_id)
    return db

@pytest.fixture()
def artifact_root(tmp_path):
    root = tmp_path
    _seed_multi_artifact(root)
    return root

def _seed_communities(tmp_path, rows: list[dict]):
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

    db = BathoBundle(tmp_path)
    db.commit_simple_table(
        "communities", rows, COMMUNITIES_SCHEMA, db.get_latest_run_id()
    )
    return db

class TestProfile:
    def test_report_structure(self, artifact_root):
        db = BathoBundle(artifact_root)
        report = build_gap_report(db, root=artifact_root)
        assert report["schema_version"] == "enrich-profile.v1"
        assert report["totals"]["entities"] == 22
        assert report["totals"]["unresolved_stubs"] == 1
        # dep entity + unresolved stub (stored under the node_modules file)
        assert report["noise"]["entities_in_noise_paths"] == 2
        assert "entity_type_distribution" in report
        assert report["degree"]["inbound_histogram"]["max"] == 0
        gaps = {g["gap"] for g in report["gaps"]}
        assert "noise_path_entities_not_quarantined" in gaps
        assert "unresolved_stub_density" in gaps

    def test_unbuilt_root_clean_error(self, tmp_path):
        db = BathoBundle(tmp_path)
        with pytest.raises(RuntimeError, match="batho build"):
            build_gap_report(db, root=tmp_path)


class TestFixtureGate:
    def _plugin(self, root: Path, rules_yaml: str) -> Path:
        pdir = root / "staging"
        pdir.mkdir(exist_ok=True)
        p = pdir / "cand.yaml"
        p.write_text(
            "schema_version: bsg-plugin.v2\nplugin_id: cand_p\nname: Cand\n"
            "version: 1.0.0\nenabled: true\nrules:\n" + rules_yaml,
            encoding="utf-8",
        )
        return p

    TARGETED_RULE = """  - rule_id: tag-func0-f0
    name: tag-func0-f0
    description: tag only func0 in f0.py — narrow to stay selective
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/f0.py"]
      name_patterns: ["func0"]
    actions:
      metadata:
        bsg.domain: demo
"""

    BROAD_RULE = """  - rule_id: tag-all
    name: tag-all
    description: matches everything
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.domain: demo
"""

    MISS_RULE = """  - rule_id: tag-none
    name: tag-none
    description: matches nothing
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["zzz_no_such_entity_zzz"]
    actions:
      metadata:
        bsg.domain: demo
"""

    def test_golden_plugin_passes(self, artifact_root):
        plugin = self._plugin(artifact_root, self.TARGETED_RULE)
        out = fixture_gate(plugin, artifact_root, selectivity_pct=10.0)
        assert out["passed"], out
        r = out["rules"][0]
        assert r["hits"] >= 1
        assert r["hit_pct"] < 10.0
        assert r["delta_nonempty"] is True

    def test_zero_hit_fails(self, artifact_root):
        # 927628d09aa6: zero hits in the strided sample is a WARNING with
        # --entities-sample escalation guidance, not a hard failure — sparse
        # valid rules whose few targets cluster off-stride were false-failing.
        plugin = self._plugin(artifact_root, self.MISS_RULE)
        out = fixture_gate(plugin, artifact_root)
        assert out["passed"]
        assert out["rules"][0]["verdict"] == "warn"
        assert "zero hits" in out["rules"][0]["reasons"][0]
        assert "--entities-sample" in out["rules"][0]["reasons"][0]

    def test_selectivity_breach_fails(self, artifact_root):
        plugin = self._plugin(artifact_root, self.BROAD_RULE)
        out = fixture_gate(plugin, artifact_root, selectivity_pct=10.0)
        assert not out["passed"]
        assert any("selectivity" in rsn for rsn in out["rules"][0]["reasons"])

    def test_deterministic_verdict(self, artifact_root):
        plugin = self._plugin(artifact_root, self.TARGETED_RULE)
        a = fixture_gate(plugin, artifact_root)
        b = fixture_gate(plugin, artifact_root)
        assert a["passed"] == b["passed"]
        assert [r["hits"] for r in a["rules"]] == [r["hits"] for r in b["rules"]]

    def _core_plugin(
        self, root: Path, plugin_id: str, version: str, rules_yaml: str
    ) -> Path:
        pdir = root / "staging"
        pdir.mkdir(exist_ok=True)
        p = pdir / f"{plugin_id}.yaml"
        p.write_text(
            f"schema_version: bsg-plugin.v2\nplugin_id: {plugin_id}\n"
            f"name: Core\nversion: {version}\nclass: core\nenabled: true\n"
            "rules:\n" + rules_yaml,
            encoding="utf-8",
        )
        return p

    def test_core_class_skips_selectivity(self, artifact_root):
        # Registered golden core plugin hitting >10% of sample: selectivity
        # exempt (spec §4.5), but the write must still produce a delta.
        plugin = self._core_plugin(
            artifact_root,
            "bsg_file_categorization",
            "1.0.0",
            """  - rule_id: core-broad
    name: core-broad
    description: hits everything
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.core_probe: probe
""",
        )
        out = fixture_gate(plugin, artifact_root, selectivity_pct=10.0)
        assert out["plugin_class"] == "core"
        assert out["passed"], out
        assert out["rules"][0]["hit_pct"] >= 10.0

    def test_core_class_requires_pinned_version(self, artifact_root):
        plugin = self._core_plugin(
            artifact_root,
            "bsg_file_categorization",
            "latest",
            """  - rule_id: r1
    name: r1
    description: x
    severity: info
    priority: 10
    enabled: true
    matchers: {}
    actions:
      metadata:
        bsg.x: 1
""",
        )
        out = fixture_gate(plugin, artifact_root)
        assert not out["passed"]
        assert any("pinned" in e for e in out["errors"])

    def test_core_class_requires_golden_registration(self, artifact_root):
        plugin = self._core_plugin(
            artifact_root,
            "unregistered_core",
            "1.0.0",
            """  - rule_id: r1
    name: r1
    description: x
    severity: info
    priority: 10
    enabled: true
    matchers: {}
    actions:
      metadata:
        bsg.x: 1
""",
        )
        out = fixture_gate(plugin, artifact_root)
        assert not out["passed"]
        assert any("golden manifest" in e for e in out["errors"])

    def test_standard_class_still_capped(self, artifact_root):
        plugin = self._plugin(artifact_root, self.BROAD_RULE)
        out = fixture_gate(plugin, artifact_root, selectivity_pct=10.0)
        assert not out["passed"]
        assert out["plugin_class"] == "standard"


class TestScore:
    _emit_telemetry = emit_telemetry

    def test_score_verdicts(self, artifact_root):
        self._emit_telemetry(
            artifact_root,
            "run2",
            {
                "schema_version": "rule-stats.v1",
                "run_kind": "plugins_apply",
                "rules_fingerprint": "abc",
                "rules_loaded": 2,
                "rules_loaded_names": ["good_rule", "dead_rule", "silent_rule"],
                "entities_updated": 3,
                "rule_hits": {"good_rule": 3},
                "plugin_hits": {"custom_dir:good": 3},
                "rule_perf": {
                    "good_rule": {"match_calls": 10, "total_ns": 500, "avg_ns": 50}
                },
                "interception_totals": {},
                "plugin_files": {"custom_dir:good": str(artifact_root / "p.yaml")},
                "per_rule": [
                    {
                        "rule": "good_rule",
                        "plugin": "custom_dir:good",
                        "entities_matched": 3,
                        "files_touched": 2,
                    },
                ],
            },
        )
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root, entity_count=22)
        by_rule = {r["rule"]: r for r in report["rules"]}
        # loaded-but-zero-hit rules surface via rules_loaded_names — and
        # without custom_dir attribution they are correctly-negative
        # built-ins: inactive (task-32), never the dead-rule ladder.
        for dead in ("dead_rule", "silent_rule"):
            assert dead in by_rule
            assert by_rule[dead]["verdict"] == "inactive"
            assert by_rule[dead]["total_hits"] == 0
            assert by_rule[dead]["latest_hits"] == 0
        # plugin file missing → stale (good_rule's plugin file doesn't exist)
        assert by_rule["good_rule"]["verdict"] == "stale"
        # entity_count param feeds coverage even before the run's own
        # context_overview row is flushed
        assert by_rule["good_rule"]["coverage_pct"] is not None
        assert by_rule["good_rule"]["avg_ns"] == 50

    def test_score_legacy_payload_zero_carry(self, artifact_root):
        """Legacy payloads (no rules_loaded_names): a rule that hit in an
        earlier run but is absent from the latest rule_hits records 0 —
        latest_hits reflects the latest run, not the last hitting run.
        Task-32: hit-then-zero is the regression/consumption signal —
        verdict regenerate, counted as bad."""
        self._emit_telemetry(
            artifact_root,
            "runA",
            {
                "schema_version": "rule-stats.v1",
                "rules_loaded": 1,
                "rule_hits": {"once_rule": 7},
                "per_rule": [{"rule": "once_rule", "plugin": "p"}],
            },
        )
        self._emit_telemetry(
            artifact_root,
            "runB",
            {
                "schema_version": "rule-stats.v1",
                "rules_loaded": 1,
                "rule_hits": {},
                "per_rule": [],
            },
        )
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["once_rule"]["latest_hits"] == 0
        assert by_rule["once_rule"]["trend"] == "falling"
        assert by_rule["once_rule"]["verdict"] == "regenerate"
        assert "dropped to zero" in by_rule["once_rule"]["reasons"][0]

    def test_no_telemetry_returns_none(self, artifact_root):
        db = BathoBundle(artifact_root)
        assert build_score_report(db, artifact_root) is None


class TestAtomicReportWrites:
    def test_mid_write_failure_leaves_no_partial(self, tmp_path, monkeypatch):
        """ENR-01: report writes are tmp+rename — a torn write_text must
        never leave a truncated overview.md at the final path."""
        from batho.modules.enrich import report as report_mod

        real_write = Path.write_text

        def torn(self, content, *a, **k):
            real_write(self, str(content)[:5])
            raise OSError("simulated mid-write crash")

        monkeypatch.setattr(Path, "write_text", torn)
        written = report_mod.write_enrich_reports(tmp_path, profile=None)
        assert written == {}
        report_dir = tmp_path / ".batho" / "report"
        review_dir = tmp_path / ".batho" / "review"
        assert not (report_dir / "overview.md").exists()
        assert not (review_dir / "review.md").exists()

    def test_happy_path_writes_final_files(self, tmp_path):
        from batho.modules.enrich import report as report_mod

        report_dir = tmp_path / ".batho" / "report"
        review_dir = tmp_path / ".batho" / "review"
        report_dir.mkdir(parents=True)
        (report_dir / "score.md").write_text("# Rule Fitness Score\n", encoding="utf-8")
        written = report_mod.write_enrich_reports(tmp_path, profile=None, score=None)
        assert (report_dir / "overview.md").exists()
        assert (review_dir / "review.md").exists()
        assert "overview" in written and "review" in written
        assert not (report_dir / ".overview.md.tmp").exists()
        assert not (review_dir / ".review.md.tmp").exists()
        assert not (
            report_dir / "score.md"
        ).exists(), "stale score.md must be deleted on write"
        assert sorted(p.name for p in report_dir.iterdir()) == [
            "overview.md"
        ], ".batho/report must contain overview.md only"

    def test_legacy_report_review_md_migrates_to_review_dir(self, tmp_path):
        from batho.modules.enrich import report as report_mod

        report_dir = tmp_path / ".batho" / "report"
        report_dir.mkdir(parents=True)
        legacy = report_dir / "review.md"
        legacy.write_text("stale review", encoding="utf-8")
        written = report_mod.write_enrich_reports(tmp_path)
        assert "review" in written
        assert not legacy.exists(), (
            "legacy .batho/report/review.md must be deleted once the "
            "replacement is durable"
        )
        assert (tmp_path / ".batho" / "review" / "review.md").exists()
        assert sorted(p.name for p in report_dir.iterdir()) == ["overview.md"]


class TestCommunitiesStat:
    def test_communities_read_from_ipc(self, tmp_path):
        """ENR-02: the communities section must come from communities.ipc
        via the manifest path — the previous `reader.get_communities()` call
        was dead code (the method doesn't exist) and always yielded 0."""
        from batho.modules.enrich.gap_report import build_gap_report
        from batho.modules.storage.arrow_bundle.schemas import (
            COMMUNITIES_SCHEMA,
        )

        _seed_multi_artifact(tmp_path)
        db = BathoBundle(tmp_path)
        db.commit_simple_table(
            "communities",
            [
                {
                    "community_id": 1,
                    "name": "svc-a",
                    "entity_count": 3,
                    "file_count": 1,
                    "is_singleton": False,
                },
                {
                    "community_id": 2,
                    "name": "tiny",
                    "entity_count": 1,
                    "file_count": 1,
                    "is_singleton": True,
                },
            ],
            COMMUNITIES_SCHEMA,
            db.get_latest_run_id(),
        )

        report = build_gap_report(db, root=tmp_path)
        assert report["communities"]["count"] == 2
        assert report["communities"]["singletons"] == 1
        top = report["communities"]["top"]
        assert [c["label"] for c in top] == ["svc-a", "tiny"]
        assert top[0]["entity_count"] == 3

    def test_top_communities_leaf_only(self, tmp_path):
        """Spec C1: top-5 non-absorbed LEAF communities — interior rows
        double-count descendants and must not appear even when larger."""
        from batho.modules.enrich.gap_report import build_gap_report
        from batho.modules.storage.arrow_bundle.schemas import (
            COMMUNITIES_SCHEMA,
        )

        _seed_multi_artifact(tmp_path)

        def row(cid, name, count, parent=None, level=0, absorbed=None):
            return {
                "community_id": cid,
                "name": name,
                "entity_count": count,
                "file_count": 1,
                "is_singleton": False,
                "parent_id": parent,
                "level": level,
                "absorbed_into": absorbed,
            }

        db = BathoBundle(tmp_path)
        db.commit_simple_table(
            "communities",
            [
                row(0, "huge-interior", 500),
                row(1, "leaf-a", 100, parent=0, level=1),
                row(2, "leaf-b", 90, parent=0, level=1),
                row(3, "leaf-c", 80),
                row(4, "absorbed-leaf", 999, absorbed=3),
            ],
            COMMUNITIES_SCHEMA,
            db.get_latest_run_id(),
        )

        report = build_gap_report(db, root=tmp_path)
        top = report["communities"]["top"]
        labels = [c["label"] for c in top]
        assert (
            "huge-interior" not in labels
        ), f"interior row must be excluded from top communities: {labels}"
        assert "absorbed-leaf" not in labels
        # entity_count desc, community_id asc tie-break: leaf-a, leaf-b, leaf-c
        assert labels == ["leaf-a", "leaf-b", "leaf-c"]
