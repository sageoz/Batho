"""tests/integration/cli/test_cli_enrich_modules_fitness_section.py — behaviour-split from tests/integration/cli/test_cli_enrich_modules.py."""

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





class TestFitnessSection:
    def test_verdict_counts_match_rollup(self, artifact_root):
        from batho.modules.enrich.scoring import (
            build_score_report,
            render_fitness_section,
        )

        TestScore._emit_telemetry(
            self,
            artifact_root,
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

        TestScore._emit_telemetry(
            self,
            artifact_root,
            "runRP",
            {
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
            },
        )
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
            "    description: tag functions\n"
            "    severity: info\n"
            "    priority: 10\n"
            "    enabled: true\n"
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
        assert (
            rs.get("rule_hits", {}).get("tag-functions", 0) >= 2
        ), f"rule_hits lost worker-applied tags: {rs.get('rule_hits')}"
        per_rule = {t["rule"]: t for t in (rs.get("per_rule") or [])}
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
        assert (
            row["verdict"] != "regenerate"
        ), f"hitting rule phantom-flagged regenerate: {row}"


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
            out = report_mod.collect_enrich_artifacts(db, None, "runX", artifact_root)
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
        assert not (
            report_dir / "score.md"
        ).exists(), "score.md must be deleted once review.md is durable"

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
        assert (report_dir / "score.md").read_text(
            encoding="utf-8"
        ) == "stale", "old-format report must survive when its replacement failed"
        assert (
            legacy_review.read_text(encoding="utf-8") == "legacy review"
        ), "legacy review.md must survive until the replacement is durable"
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
        md = (tmp_path / ".batho" / "review" / "review.md").read_text(encoding="utf-8")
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
            written = report_mod.write_enrich_reports(tmp_path, profile=bad_profile)
        assert "overview" in written
        md = (tmp_path / ".batho" / "report" / "overview.md").read_text(
            encoding="utf-8"
        )
        assert "profile unavailable" in md, "overview must fall back to the stub"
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
            {"community_id": 3, "entity_count": 5, "file_count": 1, "absorbed_into": 1},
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

    def test_replay_read_failure_logs_warning(self, artifact_root, monkeypatch):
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
            e.get("event") == "community_review_replay_read_failed" for e in logs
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
