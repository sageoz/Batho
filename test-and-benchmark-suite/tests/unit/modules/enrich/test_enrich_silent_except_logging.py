"""tests/enrich/test_arch_enrich_004_silent_except_logging.py — ARCH-ENRICH-004.

Each previously silent ``except`` degradation site must emit a structured log
event (no payload changes).
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog.testing

from batho.core.schemas import Entity, EntityType
from batho.modules.agent_layer import JOURNAL_SCHEMA
from batho.modules.agent_layer.journal import read_journal_file
from batho.modules.enrich import gap_report as gap_mod
from batho.modules.enrich import plugin_validation as pv_mod
from batho.modules.enrich import scoring as scoring_mod
from batho.modules.graph.builder.codegraph import InMemoryGraph

fg_mod = importlib.import_module("batho.modules.enrich.fixture_gate")


def _events(logs: list[dict]) -> dict[str, dict]:
    out = {}
    for entry in logs:
        event = entry.get("event")
        if event:
            out[event] = entry
    return out


class _Reader:
    def __init__(self, runs):
        self._runs = runs

    def get_all_runs(self):
        return list(self._runs)


class _ScoreDB:
    def __init__(self, runs, artifacts, raise_on_call=None):
        self._reader = _Reader(runs)
        self._artifacts = artifacts
        self._calls: dict[int, int] = {}
        self._raise_on_call = raise_on_call or {}

    def get_run_internal_id(self, run_uuid):
        return int(str(run_uuid).split("-")[-1])

    def list_runs(self):
        return self._reader.get_all_runs()

    def get_run_artifacts(self, internal):
        self._calls[internal] = self._calls.get(internal, 0) + 1
        if (
            internal in self._raise_on_call
            and self._calls[internal] >= self._raise_on_call[internal]
        ):
            raise RuntimeError("injected artifact read failure")
        return self._artifacts.get(internal, {})


class _ScoreDBWithRaise(_ScoreDB):
    def __init__(self, runs, artifacts, raise_on_call):
        super().__init__(runs, artifacts, raise_on_call=raise_on_call)


def _rule_stats() -> dict:
    return {
        "schema_version": "rule-stats.v1",
        "run_kind": "build",
        "rules_loaded": 1,
        "rules_loaded_names": ["probe_rule"],
        "rule_hits": {"probe_rule": 1},
        "per_rule": [{"rule": "probe_rule", "plugin": "custom_dir:p.yaml"}],
    }


def test_scoring_logs_delta_utility_failure(monkeypatch, tmp_path: Path):
    db = _ScoreDB(
        [{"run_uuid": "run-1", "status": "completed"}],
        {1: {"rule_stats": _rule_stats()}},
    )

    def _boom(*_a, **_k):
        raise RuntimeError("injected graph load failure")

    monkeypatch.setattr("batho.orchestrator.shared.load_graph_from_artifact", _boom)
    with structlog.testing.capture_logs() as logs:
        report = scoring_mod.build_score_report(db, tmp_path, entity_count=10)
    assert report is not None
    events = _events(logs)
    assert "score_delta_utility_failed" in events
    assert "injected graph load failure" in events["score_delta_utility_failed"].get(
        "error", ""
    )


def test_scoring_logs_context_overview_fallback_failure(tmp_path: Path):
    db = _ScoreDBWithRaise(
        [{"run_uuid": "run-1", "status": "completed"}],
        {1: {"rule_stats": _rule_stats()}},
        raise_on_call={1: 2},
    )
    preloaded = (SimpleNamespace(entities={}), {}, {}, {})
    with structlog.testing.capture_logs() as logs:
        report = scoring_mod.build_score_report(
            db, tmp_path, preloaded=preloaded, entity_count=0
        )
    assert report is not None
    events = _events(logs)
    assert "score_context_overview_failed" in events


def test_gap_report_logs_communities_read_failure(tmp_path: Path):
    entity = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "a.py"),
        start_line=1,
        end_line=2,
    )
    graph = InMemoryGraph(entities={entity.id: entity})

    class _BoomDB:
        def read_table(self, _name, *, raise_on_error=False):
            raise RuntimeError("injected communities read failure")

    with structlog.testing.capture_logs() as logs:
        report = gap_mod.build_gap_report(
            _BoomDB(),
            run_internal_id=1,
            run_uuid="run-1",
            root=tmp_path,
            preloaded=(graph, {}, {"a.py": {}}, {entity.id: "a.py"}),
        )
    assert report["communities"]["count"] == 0
    events = _events(logs)
    assert "gap_report_communities_read_failed" in events


def test_fixture_gate_logs_plugin_meta_read_failure(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("rules: [unterminated\n", encoding="utf-8")
    with structlog.testing.capture_logs() as logs:
        meta = fg_mod._candidate_plugin_meta(bad)
    assert meta == {}
    events = _events(logs)
    assert "fixture_gate_plugin_meta_read_failed" in events


def test_fixture_gate_logs_sibling_compile_failure(tmp_path: Path, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("injected sibling compile failure")

    monkeypatch.setattr(fg_mod, "_compile_candidate_content", _boom)
    with structlog.testing.capture_logs() as logs:
        compiled = fg_mod._ordered_candidate_rules(
            [{"index": 0, "source_name": "a.yaml", "content": "x", "root": tmp_path}]
        )
    assert compiled == {0: []}
    events = _events(logs)
    assert "fixture_gate_sibling_compile_failed" in events


def test_plugin_validation_logs_sibling_compile_failure(tmp_path: Path, monkeypatch):
    from batho_plugin import rule_engine

    def _boom(*_a, **_k):
        raise RuntimeError("injected path sibling compile failure")

    monkeypatch.setattr(rule_engine, "load_effective_rules", _boom)
    with structlog.testing.capture_logs() as logs:
        compiled = pv_mod._ordered_path_candidate_rules(
            [(tmp_path / "a.yaml", {})], tmp_path, write_cache=False
        )
    assert compiled == {0: []}
    events = _events(logs)
    assert "plugin_validation_sibling_compile_failed" in events


def test_journal_counts_and_logs_malformed_lines(tmp_path: Path):
    path = tmp_path / "journal.jsonl"
    good = {"schema": JOURNAL_SCHEMA, "op": "label", "member_ids": ["a"]}
    path.write_text(
        json.dumps(good)
        + "\n{not json\n"
        + "[1, 2, 3]\n"
        + '{"schema": "foreign.schema", "op": "merge"}\n',
        encoding="utf-8",
    )
    with structlog.testing.capture_logs() as logs:
        entries = read_journal_file(path)
    assert entries == [good]
    events = _events(logs)
    assert "journal_malformed_lines_skipped" in events
    assert events["journal_malformed_lines_skipped"].get("skipped") == 2
