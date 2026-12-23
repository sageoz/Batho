"""tests/integration/cli/test_cli_enrich_modules_patch_run_telemetry_scope.py — behaviour-split from tests/integration/cli/test_cli_enrich_modules.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.enrich import (
    build_gap_report,
    build_score_report,
    fixture_gate,
)

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from tests.integration.cli.test_cli_enrich_modules import _seed_communities
from tests.integration.cli.test_cli_enrich_modules import _seed_multi_artifact
from tests.integration.cli.test_cli_enrich_modules import artifact_root
from tests.support.cli_enrich_helpers import emit_telemetry as _emit_telemetry




class TestScore:
    _emit_telemetry = staticmethod(_emit_telemetry)





class TestPatchRunTelemetryScope:
    def test_patch_rule_stats_do_not_poison_trends(self, artifact_root):
        """ORC-01: a patch run's delta-scoped rule_stats (run_kind="patch")
        must not enter whole-repo history — pre-fix an empty patch row read
        as "every rule hit 0" → phantom falling trends/regenerate verdicts."""
        db = BathoBundle(artifact_root)
        self_emit = TestScore._emit_telemetry
        self_emit(
            self,
            artifact_root,
            "runA",
            {
                "schema_version": "rule-stats.v1",
                "run_kind": "plugins_apply",
                "rules_loaded": 1,
                "rules_loaded_names": ["my_rule"],
                "rule_hits": {"my_rule": 5},
                "per_rule": [{"rule": "my_rule", "plugin": "p"}],
            },
        )
        # patch run: changed-file subgraph only, no hits in the delta
        self_emit(
            self,
            artifact_root,
            "runP",
            {
                "schema_version": "rule-stats.v1",
                "run_kind": "patch",
                "rules_loaded": 1,
                "rules_loaded_names": ["my_rule"],
                "rule_hits": {},
                "per_rule": [],
            },
        )
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["my_rule"]["latest_hits"] == 5
        assert (
            by_rule["my_rule"]["trend"] != "falling"
        ), f"patch delta row poisoned the trend: {by_rule['my_rule']}"


class TestMiscatCount:
    """ENR-08: generated_or_vendor_files_marked_source must report the true
    total, not the sample-capped length."""

    def test_count_is_true_total_not_cap(self, tmp_path):
        db = BathoBundle(tmp_path)
        internal = db.create_run("r1", root_path=str(tmp_path))
        writer = db._writers[internal]
        n_miscat = 12  # > default sample_k=8
        db.upsert_file_tracking(
            [
                {
                    "file_path": "node_modules/pkg/gen.js",
                    "content_hash": "hn",
                    "mtime_ns": 1,
                    "inode": None,
                    "size": 10,
                    "is_indexed": True,
                    "last_run_id": "r1",
                }
            ]
        )
        agent_ents = [
            {
                "id": f"{tmp_path}/node_modules/pkg/gen.js::e{i}",
                "name": f"e{i}",
                "type": "FUNCTION",
                "file": str(tmp_path / "node_modules/pkg/gen.js"),
                "start_line": i,
                "end_line": i + 1,
                "signature": f"function e{i}()",
                "is_exported": True,
                "fqn": f"pkg.e{i}",
                "metadata": {"bsg.category": "SOURCE"},
            }
            for i in range(n_miscat)
        ]
        writer.write_file_artifact(
            1,
            agent={"entities": agent_ents},
            storage={"entities": []},
            rels=[],
            content_hash="hn",
        )
        db.complete_run("r1", entity_count=n_miscat, file_count=1)

        db2 = BathoBundle(tmp_path)
        report = build_gap_report(db2, root=tmp_path)
        gap = next(
            g
            for g in report["gaps"]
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
            ["ng_rule"],
            {},
            {"ng_rule": "angular"},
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
        emit(
            self,
            artifact_root,
            "h1",
            self._stats(
                ["gen_rule"],
                {"gen_rule": 12},
                {"gen_rule": "custom_dir:g.yaml"},
            ),
        )
        emit(
            self,
            artifact_root,
            "h2",
            self._stats(
                ["gen_rule"],
                {},
                {"gen_rule": "custom_dir:g.yaml"},
            ),
        )
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        by_rule = {r["rule"]: r for r in report["rules"]}
        assert by_rule["gen_rule"]["verdict"] == "regenerate"
        assert "dropped to zero" in by_rule["gen_rule"]["reasons"][0]

    def test_rollup_counts_inactive(self, artifact_root):
        emit = TestScore._emit_telemetry
        stats = self._stats(
            ["ng_rule", "gen_rule"],
            {"gen_rule": 5},
            {"ng_rule": "angular", "gen_rule": "custom_dir:g.yaml"},
        )
        for i in range(2):
            emit(self, artifact_root, f"r{i}", stats)
        db = BathoBundle(artifact_root)
        report = build_score_report(db, artifact_root)
        rollup = {p["plugin"]: p for p in report["plugins"]}
        assert rollup["angular"]["verdicts"]["inactive"] == 1
        assert rollup["angular"]["verdicts"]["disable"] == 0


class TestOverviewRender:
    """ENR-11: overview.md canonical layout — gaps live in review.md."""

    def test_layout_sections(self, artifact_root):
        from batho.modules.enrich.gap_report import render_overview_md

        _seed_communities(
            artifact_root,
            [
                {
                    "community_id": 1,
                    "name": "svc-a",
                    "entity_count": 3,
                    "file_count": 1,
                    "is_singleton": False,
                },
            ],
        )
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
        assert render_overview_md(p1) == render_overview_md(
            p2
        ), "overview.md must be byte-identical for identical payloads"

    def test_top_communities_sorted_and_capped(self, tmp_path):
        """Top-5 comes from communities.ipc: entity_count desc, id asc."""
        _seed_multi_artifact(tmp_path)
        db = _seed_communities(
            tmp_path,
            [
                {
                    "community_id": 7,
                    "name": "b",
                    "entity_count": 5,
                    "file_count": 2,
                    "is_singleton": False,
                },
                {
                    "community_id": 2,
                    "name": "a",
                    "entity_count": 5,
                    "file_count": 1,
                    "is_singleton": False,
                },
                {
                    "community_id": 9,
                    "name": "c",
                    "entity_count": 1,
                    "file_count": 1,
                    "is_singleton": True,
                },
            ],
        )
        report = build_gap_report(db, root=tmp_path)
        top = report["communities"]["top"]
        assert [(c["community_id"], c["entity_count"]) for c in top] == [
            (2, 5),
            (7, 5),
            (9, 1),
        ]


class TestReviewRender:
    """ENR-12: review.md — gaps + verdict-count fitness + community review."""

    def _emit(self, root: Path):
        TestScore._emit_telemetry(
            self,
            root,
            "run2",
            {
                "schema_version": "rule-stats.v1",
                "run_kind": "plugins_apply",
                "rules_loaded": 2,
                "rules_loaded_names": ["good_rule", "dead_rule"],
                "rule_hits": {"good_rule": 3},
                "per_rule": [
                    {"rule": "good_rule", "plugin": "p1"},
                    {"rule": "dead_rule", "plugin": "p1"},
                ],
            },
        )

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
            return {
                "rule": name,
                "plugin": "p",
                "verdict": verdict,
                "total_hits": 0,
                "latest_hits": 0,
                "trend": "zero",
                "reasons": [],
            }

        score["rules"] = [
            _rule("ina1", "inactive"),
            _rule("ina2", "inactive"),
            _rule("sh1", "shadow"),
            _rule("bad1", "regenerate"),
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
        report_mod.write_enrich_reports(dir_a, profile=profile, score=score)
        report_mod.write_enrich_reports(dir_b, profile=profile, score=score)
        for rel_path in (
            ("report", "overview.md"),
            ("review", "review.md"),
        ):
            assert (dir_a / ".batho" / rel_path[0] / rel_path[1]).read_bytes() == (
                dir_b / ".batho" / rel_path[0] / rel_path[1]
            ).read_bytes()

    def test_stub_when_no_payloads(self, tmp_path):
        from batho.modules.enrich import report as report_mod

        report_mod.write_enrich_reports(tmp_path)
        md = (tmp_path / ".batho" / "review" / "review.md").read_text(encoding="utf-8")
        assert md.startswith("# Build Review")
        assert "no review payloads" in md
