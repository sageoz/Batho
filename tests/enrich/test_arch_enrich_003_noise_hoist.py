"""tests/enrich/test_arch_enrich_003_noise_hoist.py — ARCH-ENRICH-003 regression test.

``build_gap_report`` must resolve the noise marker/suffix sets once per report
instead of re-resolving the plugin host per entity; output stays byte-identical.
"""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa

from batho.core.schemas import Entity, EntityType
from batho.modules.enrich import gap_report as gap_mod
from batho.modules.graph.builder.codegraph import InMemoryGraph


class _FakeDB:
    def __init__(self, empty_path: Path):
        self._empty_path = empty_path

    def read_table(self, _name: str, *, raise_on_error: bool = False) -> pa.Table:
        return pa.table({})


def _graph_and_map(tmp_path: Path):
    e_source = Entity(
        type=EntityType.FUNCTION,
        name="fn_source",
        file=str(tmp_path / "app" / "a.py"),
        start_line=1,
        end_line=2,
        metadata={"bsg.category": "SOURCE"},
    )
    e_noise = Entity(
        type=EntityType.FUNCTION,
        name="fn_dep",
        file=str(tmp_path / "node_modules" / "pkg" / "index.js"),
        start_line=1,
        end_line=2,
        metadata={"bsg.category": "SOURCE"},
    )
    e_custom = Entity(
        type=EntityType.FUNCTION,
        name="fn_custom",
        file=str(tmp_path / "third_party_lib" / "x.py"),
        start_line=1,
        end_line=2,
        metadata={"bsg.category": "SOURCE"},
    )
    graph = InMemoryGraph(
        entities={e.id: e for e in (e_source, e_noise, e_custom)}
    )
    eid_to_relfile = {
        e_source.id: "app/a.py",
        e_noise.id: "node_modules/pkg/index.js",
        e_custom.id: "third_party_lib/x.py",
    }
    tracking = {
        "app/a.py": {},
        "node_modules/pkg/index.js": {},
        "third_party_lib/x.py": {},
    }
    return graph, tracking, eid_to_relfile


def test_noise_sets_resolved_once_per_gap_report(tmp_path: Path, monkeypatch):
    graph, tracking, eid_map = _graph_and_map(tmp_path)
    calls = {"count": 0}
    real = gap_mod._noise_sets

    def _counting():
        calls["count"] += 1
        return real()

    monkeypatch.setattr(gap_mod, "_noise_sets", _counting)
    db = _FakeDB(tmp_path / "missing.ipc")
    report = gap_mod.build_gap_report(
        db,
        run_internal_id=1,
        run_uuid="run-1",
        root=tmp_path,
        preloaded=(graph, {}, tracking, eid_map),
    )
    assert calls["count"] == 1, f"noise sets resolved {calls['count']} times"
    assert report["noise"]["entities_in_noise_paths"] == 1
    assert report["totals"]["miscategorized_source"] == 1

    report_again = gap_mod.build_gap_report(
        db,
        run_internal_id=1,
        run_uuid="run-1",
        root=tmp_path,
        preloaded=(graph, {}, tracking, eid_map),
    )
    assert calls["count"] == 2  # once per build, not once per entity
    assert report == report_again


def test_resolved_noise_sets_are_honored(tmp_path: Path, monkeypatch):
    graph, tracking, eid_map = _graph_and_map(tmp_path)
    monkeypatch.setattr(
        gap_mod,
        "_noise_sets",
        lambda: (frozenset({"third_party_lib/"}), frozenset()),
    )
    db = _FakeDB(tmp_path / "missing.ipc")
    report = gap_mod.build_gap_report(
        db,
        run_internal_id=1,
        run_uuid="run-1",
        root=tmp_path,
        preloaded=(graph, {}, tracking, eid_map),
    )
    assert report["noise"]["entities_in_noise_paths"] == 1
    samples = [
        g["samples"]
        for g in report["gaps"]
        if g["gap"] == "generated_or_vendor_files_marked_source"
    ]
    assert samples
    assert any("third_party_lib" in sid for sid in samples[0])
