"""
tests/cli/test_enrich_modules.py

Tests for the enrichment runtime (T10/T11/T12), now in `batho.modules.enrich`:
  - build_gap_report over a synthetic artifact (enrich-profile.v1)
  - fixture_gate verdicts (`batho plugins validate` stage 2)
  - build_score_report fitness scoring from persisted rule_stats telemetry
"""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.enrich import (
    build_gap_report,
    build_score_report,
    fixture_gate,
)
from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def _seed_multi_artifact(root: Path, n_files: int = 5, ents_per_file: int = 4) -> BathoBundle:
    """Artifact with N source entities + 1 noise-dir entity + 1 unresolved stub."""
    db = BathoBundle(root)
    internal = db.create_run("r1", root_path=str(root))
    writer = db._writers[internal]
    file_id = 0
    for i in range(n_files):
        file_id += 1
        fp = f"app/f{i}.py"
        db.upsert_file_tracking([{
            "file_path": fp, "content_hash": f"h{i}", "mtime_ns": 1,
            "inode": None, "size": 10, "is_indexed": True, "last_run_id": "r1",
        }])
        agent_ents, storage_ents = [], []
        for j in range(ents_per_file):
            eid = f"{root}/{fp}::func{j}"
            agent_ents.append({
                "id": eid, "name": f"func{j}", "type": "FUNCTION",
                "file": str(root / fp), "start_line": j * 5 + 1,
                "end_line": j * 5 + 4, "signature": f"def func{j}():",
                "is_exported": True, "fqn": f"f{i}.func{j}", "metadata": {},
            })
            storage_ents.append({
                "id": eid, "raw_content": f"def func{j}():\n    pass\n",
                "syntax_glue": {"leading_whitespace": "", "trailing_whitespace": ""},
                "ast_node_type": "function_definition",
                "start_byte": j * 20, "end_byte": j * 20 + 19,
            })
        writer.write_file_artifact(
            file_id, agent={"entities": agent_ents},
            storage={"entities": storage_ents}, rels=[], content_hash=f"h{i}",
        )
    # noise-dir file + unresolved stub
    file_id += 1
    db.upsert_file_tracking([{
        "file_path": "node_modules/pkg/index.js", "content_hash": "hn",
        "mtime_ns": 1, "inode": None, "size": 10, "is_indexed": True,
        "last_run_id": "r1",
    }])
    writer.write_file_artifact(
        file_id,
        agent={"entities": [{
            "id": f"{root}/node_modules/pkg/index.js::dep",
            "name": "dep", "type": "FUNCTION", "file": str(root / "node_modules/pkg/index.js"),
            "start_line": 1, "end_line": 2, "signature": "function dep()",
            "is_exported": True, "fqn": "pkg.dep", "metadata": {},
        }, {
            "id": "unresolved:foo::bar", "name": "bar", "type": "EXTERNAL_SYMBOL",
            "file": "", "start_line": 0, "end_line": 0, "signature": None,
            "is_exported": False, "fqn": "foo.bar",
            "metadata": {"stub_resolution_state": "pending"},
        }]},
        storage={"entities": []}, rels=[], content_hash="hn",
    )
    db.complete_run("r1", entity_count=n_files * ents_per_file + 2, file_count=file_id)
    return db


@pytest.fixture()
def artifact_root(tmp_path):
    root = tmp_path
    _seed_multi_artifact(root)
    return root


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

    def _core_plugin(self, root: Path, plugin_id: str, version: str, rules_yaml: str) -> Path:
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
            artifact_root, "bsg_file_categorization", "1.0.0",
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
            artifact_root, "bsg_file_categorization", "latest",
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
            artifact_root, "unregistered_core", "1.0.0",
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
    def _emit_telemetry(self, root: Path, run_uuid: str, rule_stats: dict):
        db = BathoBundle(root)
        internal = db.create_run(run_uuid, root_path=str(root))
        db.complete_run(run_uuid, is_patch=True)
        db.finalize_run_artifacts(
            internal, artifacts={"rule_stats": rule_stats}
        )

    def test_score_verdicts(self, artifact_root):
        self._emit_telemetry(artifact_root, "run2", {
            "schema_version": "rule-stats.v1",
            "run_kind": "plugins_apply",
            "rules_fingerprint": "abc",
            "rules_loaded": 2,
            "rules_loaded_names": ["good_rule", "dead_rule", "silent_rule"],
            "entities_updated": 3,
            "rule_hits": {"good_rule": 3},
            "plugin_hits": {"custom_dir:good": 3},
            "rule_perf": {"good_rule": {"match_calls": 10, "total_ns": 500,
                                       "avg_ns": 50}},
            "interception_totals": {},
            "plugin_files": {"custom_dir:good": str(artifact_root / "p.yaml")},
            "per_rule": [
                {"rule": "good_rule", "plugin": "custom_dir:good",
                 "entities_matched": 3, "files_touched": 2},
            ],
        })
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
        self._emit_telemetry(artifact_root, "runA", {
            "schema_version": "rule-stats.v1",
            "rules_loaded": 1,
            "rule_hits": {"once_rule": 7},
            "per_rule": [{"rule": "once_rule", "plugin": "p"}],
        })
        self._emit_telemetry(artifact_root, "runB", {
            "schema_version": "rule-stats.v1",
            "rules_loaded": 1,
            "rule_hits": {},
            "per_rule": [],
        })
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
        (report_dir / "score.md").write_text(
            "# Rule Fitness Score\n", encoding="utf-8"
        )
        written = report_mod.write_enrich_reports(
            tmp_path, profile=None, score=None
        )
        assert (report_dir / "overview.md").exists()
        assert (review_dir / "review.md").exists()
        assert "overview" in written and "review" in written
        assert not (report_dir / ".overview.md.tmp").exists()
        assert not (review_dir / ".review.md.tmp").exists()
        assert not (report_dir / "score.md").exists(), (
            "stale score.md must be deleted on write"
        )
        assert sorted(p.name for p in report_dir.iterdir()) == ["overview.md"], (
            ".batho/report must contain overview.md only"
        )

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
        from batho.modules.storage.arrow_bundle.bundle import (
            resolve_bundle_dir,
        )
        from batho.modules.storage.arrow_bundle.schemas import (
            COMMUNITIES_SCHEMA,
        )
        from batho.modules.storage.arrow_bundle.writer import (
            write_simple_ipc,
        )

        _seed_multi_artifact(tmp_path)
        bundle_dir = resolve_bundle_dir(tmp_path)
        bundle_dir.mkdir(parents=True, exist_ok=True)
        comm_path = bundle_dir / "communities.ipc"
        write_simple_ipc(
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
            comm_path,
        )
        db = BathoBundle(tmp_path)
        db.register_simple_file("communities", "communities.ipc")

        db = BathoBundle(tmp_path)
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
        from batho.modules.storage.arrow_bundle.bundle import (
            resolve_bundle_dir,
        )
        from batho.modules.storage.arrow_bundle.schemas import (
            COMMUNITIES_SCHEMA,
        )
        from batho.modules.storage.arrow_bundle.writer import (
            write_simple_ipc,
        )

        _seed_multi_artifact(tmp_path)
        bundle_dir = resolve_bundle_dir(tmp_path)
        bundle_dir.mkdir(parents=True, exist_ok=True)
        comm_path = bundle_dir / "communities.ipc"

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

        write_simple_ipc(
            [
                row(0, "huge-interior", 500),
                row(1, "leaf-a", 100, parent=0, level=1),
                row(2, "leaf-b", 90, parent=0, level=1),
                row(3, "leaf-c", 80),
                row(4, "absorbed-leaf", 999, absorbed=3),
            ],
            COMMUNITIES_SCHEMA,
            comm_path,
        )
        db = BathoBundle(tmp_path)
        db.register_simple_file("communities", "communities.ipc")

        db = BathoBundle(tmp_path)
        report = build_gap_report(db, root=tmp_path)
        top = report["communities"]["top"]
        labels = [c["label"] for c in top]
        assert "huge-interior" not in labels, (
            f"interior row must be excluded from top communities: {labels}"
        )
        assert "absorbed-leaf" not in labels
        # entity_count desc, community_id asc tie-break: leaf-a, leaf-b, leaf-c
        assert labels == ["leaf-a", "leaf-b", "leaf-c"]


class TestPatchRunTelemetryScope:
    def test_patch_rule_stats_do_not_poison_trends(self, artifact_root):
        """ORC-01: a patch run's delta-scoped rule_stats (run_kind="patch")
        must not enter whole-repo history — pre-fix an empty patch row read
        as "every rule hit 0" → phantom falling trends/regenerate verdicts."""
        db = BathoBundle(artifact_root)
        self_emit = TestScore._emit_telemetry
        self_emit(self, artifact_root, "runA", {
            "schema_version": "rule-stats.v1",
            "run_kind": "plugins_apply",
            "rules_loaded": 1,
            "rules_loaded_names": ["my_rule"],
            "rule_hits": {"my_rule": 5},
            "per_rule": [{"rule": "my_rule", "plugin": "p"}],
        })
        # patch run: changed-file subgraph only, no hits in the delta
        self_emit(self, artifact_root, "runP", {
            "schema_version": "rule-stats.v1",
            "run_kind": "patch",
            "rules_loaded": 1,
            "rules_loaded_names": ["my_rule"],
            "rule_hits": {},
            "per_rule": [],
        })
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["my_rule"]["latest_hits"] == 5
        assert by_rule["my_rule"]["trend"] != "falling", (
            f"patch delta row poisoned the trend: {by_rule['my_rule']}"
        )


class TestMiscatCount:
    """ENR-08: generated_or_vendor_files_marked_source must report the true
    total, not the sample-capped length."""

    def test_count_is_true_total_not_cap(self, tmp_path):
        db = BathoBundle(tmp_path)
        internal = db.create_run("r1", root_path=str(tmp_path))
        writer = db._writers[internal]
        n_miscat = 12  # > default sample_k=8
        db.upsert_file_tracking([{
            "file_path": "node_modules/pkg/gen.js", "content_hash": "hn",
            "mtime_ns": 1, "inode": None, "size": 10, "is_indexed": True,
            "last_run_id": "r1",
        }])
        agent_ents = [
            {
                "id": f"{tmp_path}/node_modules/pkg/gen.js::e{i}",
                "name": f"e{i}", "type": "FUNCTION",
                "file": str(tmp_path / "node_modules/pkg/gen.js"),
                "start_line": i, "end_line": i + 1,
                "signature": f"function e{i}()", "is_exported": True,
                "fqn": f"pkg.e{i}",
                "metadata": {"bsg.category": "SOURCE"},
            }
            for i in range(n_miscat)
        ]
        writer.write_file_artifact(
            1,
            agent={"entities": agent_ents},
            storage={"entities": []}, rels=[], content_hash="hn",
        )
        db.complete_run("r1", entity_count=n_miscat, file_count=1)

        db2 = BathoBundle(tmp_path)
        report = build_gap_report(db2, root=tmp_path)
        gap = next(
            g for g in report["gaps"]
            if g["gap"] == "generated_or_vendor_files_marked_source"
        )
        assert gap["count"] == n_miscat
        assert len(gap["samples"]) == 8  # samples stay capped


class TestDisableVerdict:
    """ENR-07: disable requires >=3 observed runs of zero hits; fewer runs
    only earn 'regenerate' (insufficient evidence). Task-32 scope amendment:
    the ladder applies to authored (custom_dir:) rules only — these fixtures
    attribute dead_rule to custom_dir:p."""

    def _zero_hit_stats(self):
        return {
            "schema_version": "rule-stats.v1",
            "rules_loaded": 1,
            "rules_loaded_names": ["dead_rule"],
            "rule_hits": {},
            "per_rule": [{"rule": "dead_rule", "plugin": "custom_dir:p"}],
        }

    def test_zero_hits_three_runs_disable(self, artifact_root):
        emit = TestScore._emit_telemetry
        for i in range(3):
            emit(self, artifact_root, f"z{i}", self._zero_hit_stats())
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["dead_rule"]["verdict"] == "disable"

    def test_zero_hits_few_runs_regenerate(self, artifact_root):
        emit = TestScore._emit_telemetry
        for i in range(2):
            emit(self, artifact_root, f"z{i}", self._zero_hit_stats())
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["dead_rule"]["verdict"] == "regenerate"


class TestInactiveVerdict:
    """task-32/F2: zero-hit-forever built-ins are `inactive` — terminal and
    healthy, never bad. Authored rules keep the ENR-07 ladder; hit-then-zero
    is the regression/consumption signal."""

    def _stats(self, names, hits, plugin_by_rule, run_kind="build"):
        return {
            "schema_version": "rule-stats.v1",
            "run_kind": run_kind,
            "rules_loaded": len(names),
            "rules_loaded_names": names,
            "rule_hits": hits,
            "per_rule": [
                {"rule": n, "plugin": plugin_by_rule.get(n, "")} for n in names
            ],
        }

    def test_builtin_zero_hit_forever_is_inactive(self, artifact_root):
        emit = TestScore._emit_telemetry
        stats = self._stats(
            ["ng_rule"], {}, {"ng_rule": "angular"},
        )
        for i in range(3):
            emit(self, artifact_root, f"b{i}", stats)
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["ng_rule"]["verdict"] == "inactive"
        assert "never applicable" in by_rule["ng_rule"]["reasons"][0]

    def test_authored_hit_then_zero_is_regenerate(self, artifact_root):
        emit = TestScore._emit_telemetry
        emit(self, artifact_root, "h1", self._stats(
            ["gen_rule"], {"gen_rule": 12}, {"gen_rule": "custom_dir:g.yaml"},
        ))
        emit(self, artifact_root, "h2", self._stats(
            ["gen_rule"], {}, {"gen_rule": "custom_dir:g.yaml"},
        ))
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["gen_rule"]["verdict"] == "regenerate"
        assert "dropped to zero" in by_rule["gen_rule"]["reasons"][0]

    def test_rollup_counts_inactive(self, artifact_root):
        emit = TestScore._emit_telemetry
        stats = self._stats(
            ["ng_rule", "gen_rule"], {"gen_rule": 5},
            {"ng_rule": "angular", "gen_rule": "custom_dir:g.yaml"},
        )
        for i in range(2):
            emit(self, artifact_root, f"r{i}", stats)
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        rollup = {p["plugin"]: p for p in report["plugins"]}
        assert rollup["angular"]["verdicts"]["inactive"] == 1
        assert rollup["angular"]["verdicts"]["disable"] == 0


def _seed_communities(tmp_path, rows: list[dict]):
    from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

    bundle_dir = resolve_bundle_dir(tmp_path)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    write_simple_ipc(rows, COMMUNITIES_SCHEMA, bundle_dir / "communities.ipc")
    db = BathoBundle(tmp_path)
    db.register_simple_file("communities", "communities.ipc")
    return BathoBundle(tmp_path)


class TestOverviewRender:
    """ENR-11: overview.md canonical layout — gaps live in review.md."""

    def test_layout_sections(self, artifact_root):
        from batho.modules.enrich.gap_report import render_overview_md

        _seed_communities(artifact_root, [
            {"community_id": 1, "name": "svc-a", "entity_count": 3,
             "file_count": 1, "is_singleton": False},
        ])
        db = BathoBundle(artifact_root)
        profile = build_gap_report(db, root=artifact_root)
        md = render_overview_md(profile)
        for heading in (
            "## At a Glance",
            "## Top Communities",
            "## Composition",
            "## Coverage",
            "## Structure Health",
            "## See Also",
        ):
            assert heading in md, f"missing {heading}"
        assert "## Gaps" not in md
        assert "## Totals" not in md
        assert ".batho/review/review.md" in md

    def test_byte_identical_rebuild(self, artifact_root):
        from batho.modules.enrich.gap_report import render_overview_md

        db = BathoBundle(artifact_root)
        p1 = build_gap_report(db, root=artifact_root)
        p2 = build_gap_report(db, root=artifact_root)
        assert render_overview_md(p1) == render_overview_md(p2), (
            "overview.md must be byte-identical for identical payloads"
        )

    def test_top_communities_sorted_and_capped(self, tmp_path):
        """Top-5 comes from communities.ipc: entity_count desc, id asc."""
        _seed_multi_artifact(tmp_path)
        db = _seed_communities(tmp_path, [
            {"community_id": 7, "name": "b", "entity_count": 5,
             "file_count": 2, "is_singleton": False},
            {"community_id": 2, "name": "a", "entity_count": 5,
             "file_count": 1, "is_singleton": False},
            {"community_id": 9, "name": "c", "entity_count": 1,
             "file_count": 1, "is_singleton": True},
        ])
        report = build_gap_report(db, root=tmp_path)
        top = report["communities"]["top"]
        assert [
            (c["community_id"], c["entity_count"]) for c in top
        ] == [(2, 5), (7, 5), (9, 1)]


class TestReviewRender:
    """ENR-12: review.md — gaps + verdict-count fitness + community review."""

    def _emit(self, root: Path):
        TestScore._emit_telemetry(self, root, "run2", {
            "schema_version": "rule-stats.v1",
            "run_kind": "plugins_apply",
            "rules_loaded": 2,
            "rules_loaded_names": ["good_rule", "dead_rule"],
            "rule_hits": {"good_rule": 3},
            "per_rule": [
                {"rule": "good_rule", "plugin": "p1"},
                {"rule": "dead_rule", "plugin": "p1"},
            ],
        })

    def _payloads(self, artifact_root):
        db = BathoBundle(artifact_root)
        profile = build_gap_report(db, root=artifact_root)
        self._emit(artifact_root)
        db = BathoBundle(artifact_root)
        score = build_score_report(db, artifact_root)
        return profile, score

    def test_sections_and_no_per_rule_rows(self, artifact_root):
        from batho.modules.enrich.report import render_review_md

        profile, score = self._payloads(artifact_root)
        md = render_review_md(profile, score, None)
        for heading in ("## Gaps", "## Rule Fitness", "## Community Review"):
            assert heading in md, f"missing {heading}"
        assert "## Plugins" not in md
        assert "| rule |" not in md, "per-rule rows must not render"
        assert "| plugin | rules | promote |" in md
        assert "no community review bundle" in md

    def test_actionables_banner(self, artifact_root):
        from batho.modules.enrich.report import render_review_md

        profile, score = self._payloads(artifact_root)
        md = render_review_md(profile, score, None)
        assert "> **Actionables**" in md
        assert "gaps" in md

    def test_actionables_excludes_inactive(self, artifact_root):
        """task-32 test-5 pin: `inactive` rules never increment the
        actionables revisit count — regenerate/disable/stale still do."""
        import re as _re

        from batho.modules.enrich.report import render_review_md

        profile, score = self._payloads(artifact_root)

        def _rule(name, verdict):
            return {"rule": name, "plugin": "p", "verdict": verdict,
                    "total_hits": 0, "latest_hits": 0, "trend": "zero",
                    "reasons": []}

        score["rules"] = [
            _rule("ina1", "inactive"), _rule("ina2", "inactive"),
            _rule("sh1", "shadow"), _rule("bad1", "regenerate"),
        ]
        md = render_review_md(profile, score, None)
        m = _re.search(r"(\d+) (?:disable|regenerate)", md)
        # exactly one bad rule (regenerate) — the two inactive are invisible
        assert m is not None and int(m.group(1)) == 1, md[:400]

        score["rules"] = [_rule("ina1", "inactive"), _rule("sh1", "shadow")]
        md = render_review_md(profile, score, None)
        # zero bad verdicts ⇒ no verdict fragment in the banner at all
        banner_line = next(ln for ln in md.splitlines() if "Actionables" in ln)
        assert "regenerate" not in banner_line
        assert "disable" not in banner_line
        assert "stale" not in banner_line

    def test_byte_identical_rebuild(self, artifact_root):
        from batho.modules.enrich.report import render_review_md

        profile, score = self._payloads(artifact_root)
        assert render_review_md(profile, score, None) == render_review_md(
            profile, score, None
        ), "review.md must be byte-identical for identical payloads"

    def test_reports_byte_identical_across_writes(self, artifact_root, tmp_path):
        """Golden invariant: same payloads → byte-identical report files."""
        from batho.modules.enrich import report as report_mod

        profile, score = self._payloads(artifact_root)
        dir_a, dir_b = tmp_path / "a", tmp_path / "b"
        report_mod.write_enrich_reports(
            dir_a, profile=profile, score=score
        )
        report_mod.write_enrich_reports(
            dir_b, profile=profile, score=score
        )
        for rel_path in (
            ("report", "overview.md"),
            ("review", "review.md"),
        ):
            assert (
                dir_a / ".batho" / rel_path[0] / rel_path[1]
            ).read_bytes() == (
                dir_b / ".batho" / rel_path[0] / rel_path[1]
            ).read_bytes()

    def test_stub_when_no_payloads(self, tmp_path):
        from batho.modules.enrich import report as report_mod

        report_mod.write_enrich_reports(tmp_path)
        md = (tmp_path / ".batho" / "review" / "review.md").read_text(
            encoding="utf-8"
        )
        assert md.startswith("# Build Review")
        assert "no review payloads" in md


class TestFitnessSection:
    def test_verdict_counts_match_rollup(self, artifact_root):
        from batho.modules.enrich.scoring import (
            build_score_report,
            render_fitness_section,
        )

        TestScore._emit_telemetry(self, artifact_root, "run2", {
            "schema_version": "rule-stats.v1",
            "run_kind": "plugins_apply",
            "rules_loaded": 2,
            "rules_loaded_names": ["good_rule", "dead_rule"],
            "rule_hits": {"good_rule": 3},
            "per_rule": [
                {"rule": "good_rule", "plugin": "p1"},
                {"rule": "dead_rule", "plugin": "p1"},
            ],
        })
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        md = render_fitness_section(report)
        assert "| rule |" not in md
        for p in report["plugins"]:
            v = p["verdicts"]
            row = (
                f"| `{p['plugin']}` | {p['rules']} | {v['promote']} "
                f"| {v['shadow']} | {v['regenerate']} | {v['disable']} "
                f"| {v['stale']} | {v['inactive']} | {p['total_hits']} |"
            )
            assert row in md

    def test_zero_hit_rule_attributed_via_rule_perf(self, artifact_root):
        """Zero-hit rules never appear in per_rule (hit-only rows) — plugin
        attribution must fall back to rule_perf so they don't collapse into
        '(unknown)'."""
        from batho.modules.enrich.scoring import build_score_report

        TestScore._emit_telemetry(self, artifact_root, "runRP", {
            "schema_version": "rule-stats.v1",
            "run_kind": "build",
            "rules_loaded": 1,
            "rules_loaded_names": ["dead_rule"],
            "rule_hits": {},
            "per_rule": [],
            "rule_perf": {
                "dead_rule": {
                    "plugin": "custom_dir:dead.yaml",
                    "hits": 0,
                    "match_calls": 100,
                    "total_ns": 1000,
                    "avg_ns": 10,
                },
            },
        })
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["dead_rule"]["plugin"] == "custom_dir:dead.yaml"
        plugins = {p["plugin"] for p in report["plugins"]}
        assert "custom_dir:dead.yaml" in plugins
        assert "(unknown)" not in plugins


class TestRuleTelemetryRealBuild:
    """Regression: worker-applied rule hits must survive into rule_stats.

    Pre-fix the parent reconstructed a hollow in-memory graph without entity
    metadata, so `build_rule_telemetry` always scanned zero `bsg.rules`
    tags — every rule reported 0 hits / '(unknown)' plugin / regenerate.
    """

    def test_real_build_rule_hits_and_score(self, tmp_path):
        from batho.orchestrator.build import BuildOptions, run_build

        root = tmp_path / "repo"
        root.mkdir()
        (root / "batho.yaml").write_text(
            "indexer:\n  ignore_defaults: false\n"
            "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
            "  builtin_plugins: []\n  custom_rules_dir: batho-plugins\n",
            encoding="utf-8",
        )
        (root / "x.py").write_text(
            "def foo():\n    pass\n\ndef bar():\n    return foo()\n",
            encoding="utf-8",
        )
        pdir = root / "batho-plugins"
        pdir.mkdir()
        (pdir / "tag.yaml").write_text(
            "schema_version: bsg-plugin.v2\n"
            "plugin_id: tagger_p\n"
            "name: Tagger P\n"
            "version: 1.0.0\n"
            "enabled: true\n"
            "rules:\n"
            "  - rule_id: tag-functions\n"
            "    name: tag-functions\n"
            "    severity: info\n"
            "    matchers:\n"
            "      entity_types: [function]\n"
            "    actions:\n"
            "      metadata:\n"
            "        bsg.domain: tagged\n",
            encoding="utf-8",
        )
        res = run_build(
            BuildOptions(root=root, force_full=True, max_workers=1, no_progress=True)
        )
        assert res.success, res.warnings

        db = BathoBundle(root)
        rid = db.get_latest_run_id()
        iid = db.get_run_internal_id(rid)
        arts = db.get_run_artifacts(iid) or {}
        rs = arts.get("rule_stats") or {}
        assert rs.get("rule_hits", {}).get("tag-functions", 0) >= 2, (
            f"rule_hits lost worker-applied tags: {rs.get('rule_hits')}"
        )
        per_rule = {
            t["rule"]: t for t in (rs.get("per_rule") or [])
        }
        assert per_rule["tag-functions"]["plugin"] == "custom_dir:tag.yaml"
        assert per_rule["tag-functions"]["entities_matched"] >= 2
        assert per_rule["tag-functions"]["files_touched"] == 1

        # every loaded rule — including never-evaluated ones — must carry a
        # rule_perf entry with plugin attribution (no "(unknown)" rollup)
        rule_perf = rs.get("rule_perf") or {}
        for name in rs.get("rules_loaded_names") or []:
            assert name in rule_perf, f"loaded rule missing rule_perf: {name}"
        assert rule_perf["tag-functions"]["plugin"] == "custom_dir:tag.yaml"

        score = arts.get("enrich_score") or {}
        by_rule = {r["rule"]: r for r in score.get("rules") or []}
        row = by_rule.get("tag-functions")
        assert row is not None, "hitting rule missing from score report"
        assert row["latest_hits"] >= 2
        assert row["plugin"] == "custom_dir:tag.yaml"
        assert row["verdict"] != "regenerate", (
            f"hitting rule phantom-flagged regenerate: {row}"
        )


class TestCommunityReviewFaultTolerance:
    def test_bundle_failure_never_fails_enrich_collection(self, artifact_root):
        """Acceptance: failing community review must not fail the build —
        collect_enrich_artifacts degrades to community_review=None."""
        import batho.modules.enrich.community_review as cr_mod
        from batho.modules.enrich import report as report_mod

        orig = cr_mod.build_community_review_bundle
        def _boom(*a, **k):
            raise RuntimeError("injected bundle failure")
        cr_mod.build_community_review_bundle = _boom
        try:
            db = BathoBundle(artifact_root)
            out = report_mod.collect_enrich_artifacts(
                db, None, "runX", artifact_root
            )
        finally:
            cr_mod.build_community_review_bundle = orig
        assert out["community_review"] is None
        # profile/score collection still attempted (may be None on sparse
        # fixture — the point is no exception escaped)
        assert "enrich_profile" in out and "enrich_score" in out


class TestScoreMdRetention:
    """F1: the stale score.md unlink is gated on review.md being durable."""

    def test_score_md_deleted_on_successful_review_write(self, tmp_path):
        from batho.modules.enrich import report as report_mod

        report_dir = tmp_path / ".batho" / "report"
        report_dir.mkdir(parents=True)
        (report_dir / "score.md").write_text("stale", encoding="utf-8")
        written = report_mod.write_enrich_reports(tmp_path)
        assert "review" in written
        assert not (report_dir / "score.md").exists(), (
            "score.md must be deleted once review.md is durable"
        )

    def test_score_md_retained_when_review_write_fails(self, tmp_path):
        import structlog.testing

        from batho.modules.enrich import report as report_mod

        report_dir = tmp_path / ".batho" / "report"
        review_dir = tmp_path / ".batho" / "review"
        report_dir.mkdir(parents=True)
        review_dir.mkdir(parents=True)
        # A directory at the review.md path makes the atomic replace fail.
        (review_dir / "review.md").mkdir()
        (report_dir / "score.md").write_text("stale", encoding="utf-8")
        legacy_review = report_dir / "review.md"
        legacy_review.write_text("legacy review", encoding="utf-8")
        with structlog.testing.capture_logs() as logs:
            written = report_mod.write_enrich_reports(tmp_path)
        assert "overview" in written and "review" not in written
        assert (report_dir / "score.md").read_text(encoding="utf-8") == "stale", (
            "old-format report must survive when its replacement failed"
        )
        assert legacy_review.read_text(encoding="utf-8") == "legacy review", (
            "legacy review.md must survive until the replacement is durable"
        )
        events = {e.get("event") for e in logs}
        assert "enrich_report_score_retained" in events


class TestRenderDegradation:
    """F2: render exceptions degrade to stubs + warning — never raise."""

    def test_malformed_score_renders_stub_review(self, tmp_path):
        import structlog.testing

        from batho.modules.enrich import report as report_mod

        # missing "verdict" → KeyError inside render_review_md
        bad_score = {"run_uuids": ["rX"], "rules": [{"rule": "x"}]}
        with structlog.testing.capture_logs() as logs:
            written = report_mod.write_enrich_reports(tmp_path, score=bad_score)
        assert "review" in written
        md = (tmp_path / ".batho" / "review" / "review.md").read_text(
            encoding="utf-8"
        )
        assert "no review payloads" in md, "review must fall back to the stub"
        assert any(
            e.get("event") == "enrich_report_render_failed"
            and e.get("report") == "review"
            for e in logs
        )

    def test_malformed_profile_renders_stub_overview(self, tmp_path):
        import structlog.testing

        from batho.modules.enrich import report as report_mod

        # missing "totals" → KeyError inside render_overview_md
        bad_profile = {"gaps": [], "run_uuid": "rX"}
        with structlog.testing.capture_logs() as logs:
            written = report_mod.write_enrich_reports(
                tmp_path, profile=bad_profile
            )
        assert "overview" in written
        md = (tmp_path / ".batho" / "report" / "overview.md").read_text(
            encoding="utf-8"
        )
        assert "profile unavailable" in md, (
            "overview must fall back to the stub"
        )
        assert any(
            e.get("event") == "enrich_report_render_failed"
            and e.get("report") == "overview"
            for e in logs
        )


class TestCommunitySummaryPayload:
    """F3: absorbed merge tombstones are excluded from overview counts."""

    def test_absorbed_tombstones_excluded(self):
        from batho.modules.enrich.gap_report import community_summary_payload

        rows = [
            {"community_id": 1, "entity_count": 10, "file_count": 2},
            {"community_id": 2, "entity_count": 1, "file_count": 1},
            {"community_id": 3, "entity_count": 5, "file_count": 1,
             "absorbed_into": 1},
        ]
        out = community_summary_payload(rows)
        assert out["count"] == 2
        assert out["singletons"] == 1
        assert out["singleton_ratio"] == round(1 / 2, 3)
        assert {t["community_id"] for t in out["top"]} == {1, 2}

    def test_all_absorbed_yields_none_ratio(self):
        from batho.modules.enrich.gap_report import community_summary_payload

        out = community_summary_payload(
            [{"community_id": 1, "entity_count": 5, "absorbed_into": 2}]
        )
        assert out["count"] == 0
        assert out["singletons"] == 0
        assert out["singleton_ratio"] is None
        assert out["top"] == []


class TestCommunityReviewReplayVisibility:
    """F4: replay-read failures log a warning; the page still renders."""

    def test_replay_read_failure_logs_warning(
        self, artifact_root, monkeypatch
    ):
        import structlog.testing

        from batho.modules.enrich import community_review as cr_mod

        def _boom(_agent_dir):
            raise OSError("injected replay read failure")

        monkeypatch.setattr(
            "batho.modules.graph.community_replay.read_replay_report", _boom
        )
        with structlog.testing.capture_logs() as logs:
            payload = cr_mod.build_community_review_bundle(artifact_root)
        assert payload is not None
        assert payload["refinement_replay"] is None
        assert any(
            e.get("event") == "community_review_replay_read_failed"
            for e in logs
        )
        md = cr_mod.render_community_section(payload)
        assert "## Community Review" in md
        assert "Refinement replay" not in md

    def test_review_md_teaches_argumentless_apply(self):
        from batho.modules.enrich.community_review import (
            render_community_section,
        )

        bundle = {
            "bundle_hash": "abc123",
            "communities": 1,
            "candidates": 0,
            "candidate_kinds": {},
            "top_candidates": [],
            "out_dir_rel": ".batho/review",
            "config": {},
        }
        md = render_community_section(bundle)
        assert "batho communities apply\n" in md
        assert "batho communities apply decisions.json\n" not in md
        assert ".batho/agent/decisions/decisions.json" in md
