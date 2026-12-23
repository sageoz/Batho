"""Behavioral coverage for batho.mcp.status table, reconcile, and refinement helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa

from batho.mcp import status as st


class _Reader:
    def __init__(self, tables: dict[str, Any] | None = None, manifest: Any = None) -> None:
        self.tables = tables or {}
        self.manifest = manifest if manifest is not None else {}
        self.raise_for: set[str] = set()
        self.tracking: Any = {}
        self.tracking_raises = False

    def read_table(self, name: str) -> Any:
        if name in self.raise_for:
            raise RuntimeError(f"boom {name}")
        return self.tables.get(name, pa.table({}))

    def get_manifest(self) -> Any:
        if isinstance(self.manifest, Exception):
            raise self.manifest
        return self.manifest

    def get_all_file_tracking(self) -> Any:
        if self.tracking_raises:
            raise RuntimeError("tracking failed")
        return self.tracking


def test_read_table_or_none_and_rows_helpers() -> None:
    assert st.read_table_or_none(None, "t") == (None, "t: no reader")
    assert st.read_table_or_none(object(), "t") == (None, "t: reader has no read_table")

    reader = _Reader()
    reader.raise_for.add("bad")
    assert st.read_table_or_none(reader, "bad") == (None, "bad: unreadable")
    assert st.read_table_or_none(reader, "missing") == (None, "missing: missing")

    table = pa.table({"a": [1, 2]})
    assert st.read_table_or_none(_Reader({"t": table}), "t") == (table, None)

    class _BadRows:
        def to_pylist(self) -> Any:
            raise RuntimeError("nope")

    assert st.table_rows(_BadRows()) == []
    assert st.table_rows(table) == [{"a": 1}, {"a": 2}]

    assert st.safe_manifest(object()) == {}
    assert st.safe_manifest(_Reader(manifest=RuntimeError("x"))) == {}
    assert st.safe_manifest(_Reader(manifest={"generation": 2})) == {"generation": 2}


def test_artifact_identity_and_active_tables() -> None:
    ident = st.artifact_identity(
        _Reader(manifest={"schema_version": 2, "generation": "not-a-number"})
    )
    assert ident["artifact_schema_version"] == "2"
    assert ident["generation"] == 0

    reader = _Reader(manifest={"generation": 5, "active_files": {"agent_views": "x"}})
    reader.tables["runs"] = pa.table({"run_uuid": ["r1"]})
    reader.raise_for.add("agent_views")
    tables = st.active_tables(reader)
    by_name = {row["table"]: row for row in tables}
    assert by_name["agent_views"]["error"] == "unreadable"
    assert by_name["runs"]["rows"] == 1


def test_unique_entity_count_and_reconcile_counts() -> None:
    assert st._unique_entity_count(pa.table({})) == 0
    no_id = pa.table({"name": ["a", "b"]})
    assert st._unique_entity_count(no_id) == 2
    with_ids = pa.table({"entity_id": ["e1", "e1", "e2"]})
    assert st._unique_entity_count(with_ids) == 2

    runs = pa.table(
        {
            "run_uuid": ["r1"],
            "status": ["completed"],
            "entity_count": [2],
            "rel_count": [1],
            "file_count": [1],
        }
    )
    agent = pa.table({"entity_id": ["e1", "e2"], "metadata_json": [None, None]})
    rels = pa.table({"source_id": ["e1"], "target_id": ["e2"], "relation_type": ["CALLS"]})
    tracking = pa.table({"file_path": ["a.py"], "file_id": [1]})
    reader = _Reader(
        {
            "runs": runs,
            "agent_views": agent,
            "rels_views": rels,
            "file_tracking": tracking,
        }
    )
    result = st.reconcile_counts(reader)
    assert result["status"] == "ok"
    assert result["delta"] == {
        "entities": 0,
        "relationships": 0,
        "files": 0,
    }

    # drift: run counts differ from views
    runs_drift = pa.table(
        {
            "run_uuid": ["r1"],
            "status": ["completed"],
            "entity_count": [9],
            "rel_count": [1],
            "file_count": [1],
        }
    )
    reader_drift = _Reader(
        {
            "runs": runs_drift,
            "agent_views": agent,
            "rels_views": rels,
            "file_tracking": tracking,
        }
    )
    drift = st.reconcile_counts(reader_drift)
    assert drift["status"] == "drift"
    assert drift["delta"]["entities"] == -7

    # unverifiable: no completed run
    runs_pending = pa.table(
        {"run_uuid": ["r1"], "status": ["running"], "entity_count": [1], "rel_count": [0], "file_count": [1]}
    )
    reader_pending = _Reader({"runs": runs_pending, "agent_views": agent})
    assert st.reconcile_counts(reader_pending)["status"] == "unverifiable"

    # unverifiable: missing runs table
    assert st.reconcile_counts(_Reader())["status"] == "unverifiable"

    # unverifiable: non-integer counts
    runs_bad = pa.table(
        {"run_uuid": ["r1"], "status": ["completed"], "entity_count": ["x"], "rel_count": [1], "file_count": [1]}
    )
    reader_bad = _Reader({"runs": runs_bad, "agent_views": agent, "rels_views": rels, "file_tracking": tracking})
    assert st.reconcile_counts(reader_bad)["status"] == "unverifiable"


def test_file_paths_by_id_and_metadata_coverage(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    reader = _Reader()
    reader.tracking = {
        str(root / "a.py"): {"file_id": 1},
        str(root / "b.py"): {"file_id": "bad"},
        "c.py": {"file_id": 3},
    }
    paths = st.file_paths_by_id(reader, root)
    assert paths == {1: "a.py", 3: "c.py"}

    reader.tracking_raises = True
    reader.tables["file_tracking"] = pa.table(
        {"file_path": ["x.py"], "file_id": [9]}
    )
    assert st.file_paths_by_id(reader, None) == {9: "x.py"}

    rows = pa.table(
        {
            "entity_id": ["e1", "e2", "unresolved:x"],
            "entity_type": ["FUNCTION", "FUNCTION", "EXTERNAL_SYMBOL"],
            "file_id": [1, 2, 3],
            "metadata_json": [
                json.dumps({"bsg.category": "code", "bsg.domain": "core"}),
                json.dumps({"bsg.quarantined": True, "bsg.category": "noise"}),
                json.dumps({"stub_resolution_state": "pending"}),
            ],
        }
    )
    reader2 = _Reader({"agent_views": rows})
    reader2.tracking = {
        str(tmp_path / "src" / "vendor.py"): {"file_id": 1},
        str(tmp_path / "gen.py"): {"file_id": 2},
        str(tmp_path / "x.py"): {"file_id": 3},
    }
    coverage = st.metadata_coverage(reader2, root=tmp_path, include_quarantined=False)
    assert coverage["rows_total"] == 3
    assert coverage["rows_scanned"] == 2
    assert coverage["gaps"]["pending_stubs"] == 1
    assert coverage["gaps"]["pending_stubs_unquarantined"] == 1

    all_rows = st.metadata_coverage(reader2, root=tmp_path, include_quarantined=True)
    assert all_rows["rows_scanned"] == 3

    assert st.metadata_coverage(_Reader(), root=None)["rows_total"] == 0


def test_raw_refinement_config_and_status(tmp_path: Path) -> None:
    assert st.raw_refinement_config(tmp_path) == {}
    (tmp_path / "batho.yaml").write_text(
        "refinement_loop:\n  enabled: true\n  mode: apply\n", encoding="utf-8"
    )
    raw = st.raw_refinement_config(tmp_path)
    assert raw["mode"] == "apply"

    (tmp_path / "batho.yaml").write_text("not: [valid", encoding="utf-8")
    assert st.raw_refinement_config(tmp_path) == {}

    status = st.refinement_status(None)
    assert status["enabled"] is True
    assert status["mode"] == "shadow"
    assert status["journal_head"] == 0

    status2 = st.refinement_status(tmp_path)
    assert set(status2) == {"enabled", "mode", "unattended_enabled", "journal_head"}

    assert st.server_status("1.0", "5")["tool_count"] == 5
    assert st.server_status("1.0", "bad")["tool_count"] == 0
