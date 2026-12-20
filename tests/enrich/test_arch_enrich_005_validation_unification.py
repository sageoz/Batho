"""ARCH-ENRICH-005 regression: one shared stage-2 batch implementation.

Path-mode plugin validation and inline content validation must delegate to the
same stage-2 batch runner (shared sample/builtin load, sibling compile, and
per-file gate assignment) rather than carrying duplicated orchestration.
"""

from __future__ import annotations

from pathlib import Path

from batho.core.schemas import Entity, EntityType
import importlib

from batho.modules.enrich import plugin_validation as pv

fg = importlib.import_module("batho.modules.enrich.fixture_gate")
from batho.modules.graph.builder.codegraph import InMemoryGraph

PLUGIN = """\
schema_version: bsg-plugin.v2
plugin_id: unify_probe
name: Unify Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: tag-f0
    name: tag-f0
    description: hits f0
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


def _sample() -> InMemoryGraph:
    entities = {
        "e0": Entity(
            type=EntityType.FUNCTION,
            name="f0",
            file="pkg/m0.py",
            start_line=1,
            end_line=2,
        )
    }
    for i in range(1, 20):
        entities[f"e{i}"] = Entity(
            type=EntityType.FUNCTION,
            name=f"other_{i}",
            file=f"pkg/m{i}.py",
            start_line=1,
            end_line=2,
        )
    return InMemoryGraph(entities=entities, relationships=[])


def test_path_and_content_batches_delegate_to_same_stage2_runner(
    tmp_path: Path, monkeypatch
) -> None:
    assert hasattr(fg, "run_fixture_gates_batch"), (
        "shared stage-2 batch runner missing"
    )
    calls = []
    real = fg.run_fixture_gates_batch

    def _counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(fg, "run_fixture_gates_batch", _counting)
    monkeypatch.setattr(fg, "load_gate_sample_graph", lambda root, n: (_sample(), None))
    monkeypatch.setattr(fg, "load_gate_builtins", lambda root: [])
    monkeypatch.setattr(pv, "load_gate_sample_graph", lambda root, n: (_sample(), None))
    monkeypatch.setattr(pv, "load_gate_builtins", lambda root: [])

    plugin_path = tmp_path / "candidate.yaml"
    plugin_path.write_text(PLUGIN, encoding="utf-8")

    path_results = pv.validate_plugin_paths([plugin_path], tmp_path)
    content_results = fg.validate_plugin_batch(
        [("candidate.yaml", PLUGIN)], tmp_path
    )

    assert len(calls) == 2
    assert path_results[0]["gate"]["passed"] is True
    assert content_results[0]["fixture_result"]["passed"] is True
    assert path_results[0]["gate"] == content_results[0]["fixture_result"]
