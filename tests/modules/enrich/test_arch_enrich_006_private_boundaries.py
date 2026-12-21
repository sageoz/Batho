"""ARCH-ENRICH-006: enrich uses public storage/SDK boundaries."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pyarrow as pa

from batho.core.schemas import Entity, EntityType
from batho.modules.enrich import gap_report as gap_report_module
from batho.modules.enrich import scoring as scoring_module
from batho.modules.graph.builder.codegraph import InMemoryGraph

fixture_gate_module = importlib.import_module("batho.modules.enrich.fixture_gate")


def test_arch_enrich_006_no_storage_private_reaches() -> None:
    for module in (gap_report_module, scoring_module):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "_active_or_empty" not in source
        assert "db._reader" not in source
        assert "._reader.get_all_runs" not in source


def test_arch_enrich_006_fixture_gate_has_no_private_sdk_imports() -> None:
    source = Path(fixture_gate_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "batho_plugin.rule_engine" or node.module.startswith(
                "batho_plugin.rule_engine."
            ):
                for alias in node.names:
                    assert not alias.name.startswith("_"), (
                        f"private rule_engine import: {alias.name}"
                    )


def test_arch_enrich_006_rule_engine_attr_fails_fast_on_drift() -> None:
    try:
        fixture_gate_module._require_rule_engine_attr("__missing_attr__")
    except RuntimeError as exc:
        assert "drifted" in str(exc)
        assert "__missing_attr__" in str(exc)
    else:
        raise AssertionError("expected RuntimeError for missing facade attribute")


def test_arch_enrich_006_gap_report_reads_communities_via_public_read_table() -> None:
    calls: list[tuple[str, bool]] = []

    class _DB:
        def read_table(self, name: str, *, raise_on_error: bool = False) -> pa.Table:
            calls.append((name, raise_on_error))
            return pa.table({})

    entity = Entity(
        type=EntityType.FUNCTION,
        name="a",
        file="/repo/a.py",
        start_line=1,
        end_line=2,
    )
    graph = InMemoryGraph(entities={entity.id: entity})

    report = gap_report_module.build_gap_report(
        _DB(),
        run_internal_id=1,
        run_uuid="r1",
        root=Path("/repo"),
        preloaded=(graph, {}, {}, {entity.id: "a.py"}),
    )

    assert calls == [("communities", True)]
    assert report["communities"]["count"] == 0
