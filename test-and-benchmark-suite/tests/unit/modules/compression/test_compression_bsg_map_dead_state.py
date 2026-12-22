"""tests/modules/compression/test_arch_comp_004_bsg_map_dead_state.py — ARCH-COMP-004.

The never-populated snapshot/view state is deleted; snapshot-dependent APIs
are gone; render_storage_view stops advertising always-dead coverage metrics;
render_agent_view keeps its fixed default behavior.
"""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from batho.core.schemas import Entity, EntityType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.graph.builder.codegraph import InMemoryGraph

_ROOT = "/repo"


def _graph() -> InMemoryGraph:
    entities = [
        Entity(
            type=EntityType.FUNCTION,
            name="fn",
            file=f"{_ROOT}/src/a.py",
            start_line=1,
            end_line=3,
            metadata={"docstring": "x" * 300},
        ),
        Entity(
            type=EntityType.SYNTAX_GLUE,
            name="glue",
            file=f"{_ROOT}/src/a.py",
            start_line=4,
            end_line=4,
            metadata={},
        ),
    ]
    return InMemoryGraph(entities={e.id: e for e in entities})


def test_dead_snapshot_state_and_apis_removed():
    field_names = {f.name for f in fields(BSGMap)}
    assert "_file_snapshots" not in field_names
    assert "_view_config" not in field_names
    assert "_view_cache_dirty" not in field_names
    assert not hasattr(BSGMap, "reconstruct_file")
    assert not hasattr(BSGMap, "verify_file_integrity")
    assert not hasattr(BSGMap, "_get_agent_view_config")


def test_storage_view_drops_always_unknown_coverage_keys():
    bsg = BSGMap.build(_graph(), root=_ROOT)
    view = bsg.render_storage_view()

    assert "snapshot_count" not in view
    assert "fully_covered_files" not in view
    assert "byte_coverage" not in view
    assert "snapshot" not in view["files"][0]
    assert view["view_type"] == "storage"
    assert view["entity_count"] == 2
    assert view["file_count"] == 1
    assert "includes_raw_content" in view
    assert "opaque_files" in view


def test_agent_view_uses_fixed_defaults():
    bsg = BSGMap.build(_graph(), root=_ROOT)
    view, stats = bsg.render_agent_view()
    assert view["includes_syntax_glue"] is False
    files = view["files"]
    assert len(files) == 1
    entity_rows = files[0]["entities"]
    assert all(row["type"] != "SYNTAX_GLUE" for row in entity_rows)
    docstring = (entity_rows[0].get("metadata") or {}).get("docstring")
    assert docstring is not None
    assert docstring.endswith("...")
    assert len(docstring) == 203
    assert stats["truncated"] is False
