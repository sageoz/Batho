"""tests/enrich/test_fixture_gate_inline.py — inline fixture gate and shared validation service.

Covers ME-2: path/content parity (valid, selectivity breach, zero-hit warn,
ENR-06 sibling conflicts, schema invalid), validate_plugin_batch degraded mode,
zero-write filesystem contracts, and CLI/refine_apply/shared-service parity.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest
import yaml

from batho.core.schemas import Entity, EntityType
from batho.modules.enrich.fixture_gate import (
    fixture_gate,
    validate_plugin_batch,
)
from batho.modules.enrich.plugin_validation import (
    validate_plugin_contents,
    validate_plugin_paths,
)
from batho.modules.graph.builder.codegraph import InMemoryGraph
from batho_plugin.rule_engine import validate_plugin_content

VALID_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_candidate
name: Inline Candidate
version: 1.0.0
enabled: true
rules:
  - rule_id: hit-one
    name: hit-one
    description: matches exactly one sampled entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/m0.py"]
      name_patterns: ["f0"]
    actions:
      metadata:
        bsg.test.one: true
"""

BROAD_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_candidate
name: Inline Candidate
version: 1.0.0
enabled: true
rules:
  - rule_id: hit-all
    name: hit-all
    description: matches every sampled entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.test.all: true
"""

ZERO_HIT_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_candidate
name: Inline Candidate
version: 1.0.0
enabled: true
rules:
  - rule_id: hit-none
    name: hit-none
    description: targets cluster off the sample stride
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/clustered_target_*.py"]
    actions:
      metadata:
        bsg.test.none: true
"""

INVALID_SCHEMA_PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: inline_bad
name: Inline Bad
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-priority
    name: bad-priority
    description: priority has the wrong type
    severity: warning
    priority: not-an-integer
    enabled: true
    matchers:
      file_patterns: ["**/m0.py"]
    actions:
      metadata:
        bsg.test.bad: true
"""

CONFLICT_A = """\
schema_version: bsg-plugin.v2
plugin_id: conf_a
name: Conf A
version: 1.0.0
enabled: true
rules:
  - rule_id: dom-a
    name: dom-a
    description: writes checkout
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/m0.py"]
    actions:
      metadata:
        bsg.domain: checkout
"""

CONFLICT_B = """\
schema_version: bsg-plugin.v2
plugin_id: conf_b
name: Conf B
version: 1.0.0
enabled: true
rules:
  - rule_id: dom-b
    name: dom-b
    description: writes auth
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/m0.py"]
    actions:
      metadata:
        bsg.domain: auth
"""

ARTIFACT_HITTING = """\
schema_version: bsg-plugin.v2
plugin_id: test_p
name: Test P
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-func0
    name: tag-func0
    description: tags func0 in f0.py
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

ARTIFACT_BROAD = """\
schema_version: bsg-plugin.v2
plugin_id: test_p
name: Test P
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-all
    name: tag-all
    description: matches every artifact entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.domain: broad
"""

ARTIFACT_ZERO_HIT = """\
schema_version: bsg-plugin.v2
plugin_id: test_p
name: Test P
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-none
    name: tag-none
    description: matches no artifact entity
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/*.zig"]
    actions:
      metadata:
        bsg.domain: none
"""


@pytest.fixture(autouse=True)
def _quiet_logs():
    from batho.utils.logging import configure_logging

    configure_logging(quiet=True)


def _sample_graph() -> InMemoryGraph:
    entities = {
        f"ent|FUNCTION|pkg/m{i}.py|||||f{i}": Entity(
            type=EntityType.FUNCTION,
            name=f"f{i}",
            file=f"pkg/m{i}.py",
            start_line=1,
            end_line=2,
        )
        for i in range(20)
    }
    return InMemoryGraph(entities=entities, relationships=[])


def _gate_core(gate: dict) -> dict:
    return {
        "passed": gate.get("passed"),
        "sample_size": gate.get("sample_size"),
        "selectivity_pct": gate.get("selectivity_pct"),
        "selectivity_passed": gate.get("selectivity_passed"),
        "rules": [
            {
                "rule": r.get("rule"),
                "verdict": r.get("verdict"),
                "hits": r.get("hits"),
                "hit_pct": r.get("hit_pct"),
                "reasons": list(r.get("reasons") or []),
            }
            for r in (gate.get("rules") or [])
        ],
        "candidate_conflicts": list(gate.get("candidate_conflicts") or []),
        "errors": list(gate.get("errors") or []),
    }


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, int]]:
    snapshot: dict[str, tuple[str, int, int]] = {}
    if not root.exists():
        return snapshot
    for current, dirs, files in os.walk(root, topdown=True):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        current_path = Path(current)
        rel_dir = current_path.relative_to(root).as_posix()
        snapshot[rel_dir + "/"] = ("dir", 0, 0)
        for name in sorted(files):
            path = current_path / name
            stat = path.lstat()
            snapshot[path.relative_to(root).as_posix()] = (
                "file",
                stat.st_size,
                stat.st_mtime_ns,
            )
    return snapshot


class TestInlineFixtureGateParity:
    @pytest.mark.parametrize(
        "body,expected_passed,expected_verdict,expected_sel",
        [
            (VALID_PLUGIN, True, "pass", True),
            (BROAD_PLUGIN, False, "fail", False),
            (ZERO_HIT_PLUGIN, True, "warn", True),
            (INVALID_SCHEMA_PLUGIN, False, None, False),
        ],
    )
    def test_path_and_content_parity(
        self,
        tmp_path: Path,
        body: str,
        expected_passed: bool,
        expected_verdict: str | None,
        expected_sel: bool,
    ):
        plugin_path = (tmp_path / "candidate.yaml").resolve()
        plugin_path.write_text(body, encoding="utf-8")
        source_name = plugin_path.as_posix()

        path_result = fixture_gate(
            plugin_path,
            tmp_path,
            sample_graph=_sample_graph(),
            builtin_rules=[],
        )
        content_result = fixture_gate(
            content=body,
            source_name=source_name,
            root=tmp_path,
            sample_graph=_sample_graph(),
            builtin_rules=[],
        )
        dict_result = fixture_gate(
            content=yaml.safe_load(body),
            source_name=source_name,
            root=tmp_path,
            sample_graph=_sample_graph(),
            builtin_rules=[],
        )

        assert path_result == content_result
        if body is INVALID_SCHEMA_PLUGIN:
            assert dict_result["passed"] == path_result["passed"]
            assert dict_result["errors"] == path_result["errors"]
            assert dict_result["rules"] == path_result["rules"]
            assert dict_result["load_errors"]
        else:
            assert dict_result == path_result
        assert path_result["passed"] is expected_passed
        assert path_result["selectivity_passed"] is expected_sel
        assert isinstance(path_result["sample_size"], int)
        assert isinstance(path_result["selectivity_pct"], float)
        if expected_verdict is not None:
            rule = path_result["rules"][0]
            assert rule["verdict"] == expected_verdict
            assert isinstance(rule["hits"], int)
            assert isinstance(rule["hit_pct"], float)
        if body is BROAD_PLUGIN:
            assert "selectivity" in " ".join(path_result["rules"][0]["reasons"])
        if body is ZERO_HIT_PLUGIN:
            assert "zero hits" in path_result["rules"][0]["reasons"][0]
        if body is INVALID_SCHEMA_PLUGIN:
            assert path_result["errors"] == ["no rules compiled from plugin"]
            assert path_result["load_errors"]

    def test_sibling_conflict_parity_path_vs_content(self, tmp_path: Path, monkeypatch):
        import importlib

        fg = importlib.import_module("batho.modules.enrich.fixture_gate")
        pv = importlib.import_module("batho.modules.enrich.plugin_validation")

        def fake_sample(root, sample_size):
            return _sample_graph(), None

        monkeypatch.setattr(fg, "load_gate_sample_graph", fake_sample)
        monkeypatch.setattr(fg, "load_gate_builtins", lambda root: [])
        monkeypatch.setattr(pv, "load_gate_sample_graph", fake_sample)
        monkeypatch.setattr(pv, "load_gate_builtins", lambda root: [])

        a_path = tmp_path / "a.yaml"
        b_path = tmp_path / "b.yaml"
        a_path.write_text(CONFLICT_A, encoding="utf-8")
        b_path.write_text(CONFLICT_B, encoding="utf-8")

        path_results = validate_plugin_paths([a_path, b_path], tmp_path)
        content_results = validate_plugin_batch(
            [("a.yaml", CONFLICT_A), ("b.yaml", CONFLICT_B)], tmp_path
        )

        for path_res, content_res in zip(path_results, content_results):
            assert path_res["valid"] and content_res["valid"]
            assert path_res["gate"]["passed"] is False
            assert content_res["fixture_result"]["passed"] is False
            assert path_res["gate"] == content_res["fixture_result"] == content_res["gate"]
            conflicts = content_res["gate"]["candidate_conflicts"]
            assert conflicts
            assert any(
                {c["rule_a"], c["rule_b"]} == {"dom-a", "dom-b"}
                for c in conflicts
            )
            assert any(
                "bsg.domain" in str(c.get("overlap", "")) for c in conflicts
            )

    def test_batch_shared_load_and_deterministic_order(self, tmp_path: Path, monkeypatch):
        import importlib

        fg = importlib.import_module("batho.modules.enrich.fixture_gate")

        counts = {"sample": 0, "builtins": 0}

        def fake_sample(root, sample_size):
            counts["sample"] += 1
            return _sample_graph(), None

        def fake_builtins(root):
            counts["builtins"] += 1
            return []

        monkeypatch.setattr(fg, "load_gate_sample_graph", fake_sample)
        monkeypatch.setattr(fg, "load_gate_builtins", fake_builtins)

        files = [
            ("z.yaml", ZERO_HIT_PLUGIN),
            ("a.yaml", VALID_PLUGIN),
            ("b.yaml", BROAD_PLUGIN),
        ]
        results = validate_plugin_batch(files, tmp_path)
        assert counts == {"sample": 1, "builtins": 1}
        assert [r["plugin_file"] for r in results] == ["z.yaml", "a.yaml", "b.yaml"]
        assert [r["degraded"] for r in results] == [False, False, False]
        assert results[0]["fixture_result"]["rules"][0]["verdict"] == "warn"
        assert results[1]["fixture_result"]["passed"] is True
        assert results[2]["fixture_result"]["passed"] is False
        assert results[2]["fixture_result"]["selectivity_passed"] is False
        assert results[0]["fixture_result"] is results[0]["gate"]

    def test_validate_fixtures_false_skips_sample_load(self, tmp_path: Path, monkeypatch):
        import importlib

        fg = importlib.import_module("batho.modules.enrich.fixture_gate")
        pv = importlib.import_module("batho.modules.enrich.plugin_validation")

        def fail_load(*args, **kwargs):
            raise AssertionError("sample graph must not load")

        monkeypatch.setattr(fg, "load_gate_sample_graph", fail_load)
        monkeypatch.setattr(pv, "load_gate_sample_graph", fail_load)

        results = validate_plugin_batch(
            [("ok.yaml", VALID_PLUGIN), ("bad.yaml", INVALID_SCHEMA_PLUGIN)],
            tmp_path,
            validate_fixtures=False,
        )
        assert len(results) == 2
        assert results[0]["valid"] is True
        assert results[1]["valid"] is False
        for result in results:
            assert result["degraded"] is True
            assert result["fixture_result"] is None
            assert "gate" not in result

        via_service = validate_plugin_contents(
            [("ok.yaml", VALID_PLUGIN)], tmp_path, validate_fixtures=False
        )
        assert via_service[0]["degraded"] is True
        assert via_service[0]["fixture_result"] is None
        assert "gate" not in via_service[0]

        a_path = tmp_path / "a.yaml"
        a_path.write_text(VALID_PLUGIN, encoding="utf-8")
        path_results = validate_plugin_paths(
            [a_path], tmp_path, validate_fixtures=False
        )
        assert path_results[0]["degraded"] is True
        assert path_results[0]["fixture_result"] is None
        assert "gate" not in path_results[0]

    def test_invalid_only_batch_does_not_load_sample(self, tmp_path: Path, monkeypatch):
        import importlib

        fg = importlib.import_module("batho.modules.enrich.fixture_gate")

        def fail_load(*args, **kwargs):
            raise AssertionError("sample graph must not load for ineligible files")

        monkeypatch.setattr(fg, "load_gate_sample_graph", fail_load)
        results = validate_plugin_batch(
            [("bad.yaml", INVALID_SCHEMA_PLUGIN)], tmp_path
        )
        assert results[0]["valid"] is False
        assert results[0]["errors"]
        assert "gate" not in results[0]
        assert results[0]["fixture_result"] is None
        assert results[0]["degraded"] is False


class TestInlineZeroWrites:
    def test_content_and_batch_leave_repo_and_batho_untouched(self, tmp_path: Path):
        from tests.cli.test_enrich_modules import _seed_multi_artifact

        repo = (tmp_path / "repo").resolve()
        repo.mkdir()
        _seed_multi_artifact(repo)
        agent_dir = repo / ".batho" / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "journal.jsonl").write_text("", encoding="utf-8")
        review_dir = repo / ".batho" / "review"
        review_dir.mkdir(parents=True, exist_ok=True)
        (review_dir / "review.md").write_text("# review\n", encoding="utf-8")
        staged = repo / "staged.yaml"
        staged.write_text(ARTIFACT_HITTING, encoding="utf-8")

        watched = [
            repo,
            repo / ".batho" / "cache",
            repo / ".batho" / "agent",
            repo / ".batho" / "artifact",
            repo / ".batho" / "review",
        ]
        before = {str(path): _snapshot_tree(path) for path in watched}

        assert validate_plugin_content(
            ARTIFACT_HITTING, source_name="inline.yaml", strict=True
        )["valid"]
        gate_text = fixture_gate(
            content=ARTIFACT_HITTING, source_name="inline.yaml", root=repo
        )
        assert gate_text["passed"], gate_text
        gate_dict = fixture_gate(
            content=yaml.safe_load(ARTIFACT_HITTING),
            source_name="inline-dict.yaml",
            root=repo,
        )
        assert gate_dict["passed"], gate_dict
        batch_results = validate_plugin_batch(
            [("inline.yaml", ARTIFACT_HITTING)], repo
        )
        assert batch_results[0]["valid"] is True
        assert batch_results[0]["fixture_result"]["passed"] is True
        path_gate = fixture_gate(staged, repo, write_cache=False)
        assert path_gate["passed"], path_gate

        after = {str(path): _snapshot_tree(path) for path in watched}
        assert after == before
        assert not (repo / ".batho" / "cache").exists()


def _validate_ns(**kw) -> argparse.Namespace:
    kw.setdefault("json", False)
    kw.setdefault("entities_sample", 2000)
    kw.setdefault("selectivity", 10.0)
    kw.setdefault("path", None)
    kw.setdefault("root", Path("."))
    return argparse.Namespace(**kw)


class TestValidationServiceParity:
    @pytest.mark.asyncio
    async def test_cli_refine_apply_and_shared_service_parity(
        self, tmp_path: Path, capsys
    ):
        from batho.cli.plugins import _cmd_validate
        from batho.mcp.registry import RepoRegistry
        from batho.mcp.server import create_app
        from tests.cli.test_enrich_modules import _seed_multi_artifact

        repo = (tmp_path / "repo").resolve()
        repo.mkdir()
        _seed_multi_artifact(repo)
        plugin_dir = repo / ".batho" / "agent" / "plugins"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        plugin_path = plugin_dir / "candidate.yaml"

        registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
        registry.add("parity", str(repo))
        app = create_app(registry_path=registry.config_path, disabled_tools=set())

        cases = [
            ("valid", ARTIFACT_HITTING, True, False),
            ("broad", ARTIFACT_BROAD, False, False),
            ("zero_hit", ARTIFACT_ZERO_HIT, True, True),
        ]
        for label, body, expected_passed, expect_warnings in cases:
            plugin_path.write_text(body, encoding="utf-8")
            capsys.readouterr()
            cli_code = _cmd_validate(
                _validate_ns(path=plugin_path, root=repo, json=True)
            )
            cli_payload = json.loads(capsys.readouterr().out)
            cli_entry = cli_payload["files"][0]

            path_results = validate_plugin_paths([plugin_path], repo)
            content_results = validate_plugin_batch(
                [(plugin_path.as_posix(), body)], repo
            )

            assert cli_code == (0 if expected_passed else 1), label
            assert cli_entry["valid"] == path_results[0]["valid"] == content_results[0]["valid"]
            assert path_results[0]["plugin_file"] == cli_entry["plugin_file"]
            assert _gate_core(cli_entry["gate"]) == _gate_core(
                path_results[0]["gate"]
            ) == _gate_core(content_results[0]["fixture_result"])
            assert content_results[0]["gate"] == content_results[0]["fixture_result"]

            res = await app.call_tool("refine_apply", {"repo": "parity", "dry_run": True})
            structured = res.structured_content
            validation = structured["validation"]
            assert validation["validated_files"] == 1, label
            assert validation["passed"] is expected_passed, label
            assert res.is_error is (not expected_passed), label
            if expect_warnings:
                assert validation["warnings"], label
            else:
                assert validation["warnings"] == [], label
            if not expected_passed:
                assert validation["errors"], label
