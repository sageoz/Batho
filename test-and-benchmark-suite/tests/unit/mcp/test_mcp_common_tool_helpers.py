"""Unit coverage for batho.mcp.tools_impl.common helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import ref

import pyarrow as pa
import pytest

from batho.mcp.metadata import NodeProjection
from batho.mcp.tools_impl import common as common_mod
from batho.utils.path_sanitizer import PathSecurityError


class _FakeReader:
    def __init__(self, table: pa.Table, tracking: dict[str, dict] | None = None):
        self._table = table
        self._tracking = tracking or {}

    def read_table(self, logical_name: str) -> pa.Table:
        return self._table

    def get_all_file_tracking(self) -> dict[str, dict]:
        return self._tracking


def _agent_table(rows: list[dict[str, Any]]) -> pa.Table:
    return pa.table(
        {
            "entity_id": [r["entity_id"] for r in rows],
            "name": [r.get("name", "") for r in rows],
            "entity_type": [r.get("entity_type", "FUNCTION") for r in rows],
            "file_id": [r.get("file_id", 0) for r in rows],
            "metadata_json": [r.get("metadata_json") for r in rows],
        }
    )


def test_project_path_entry_preserves_structural_fields_and_filters_metadata() -> None:
    entry = {
        "entity_id": "e1",
        "relation_type": "CALLS",
        "direction": "forward",
        "name": "main",
        "metadata": {"bsg.domain": "core", "other": 1},
        "metadata_truncated": ["bsg.domain"],
        "extra": "dropped",
    }
    assert common_mod._project_path_entry(entry, None) is entry

    projection = NodeProjection(
        fields=("name", "metadata", "metadata_truncated"),
        metadata_keys=("bsg.domain",),
    )
    projected = common_mod._project_path_entry(entry, projection)
    assert projected == {
        "entity_id": "e1",
        "relation_type": "CALLS",
        "direction": "forward",
        "name": "main",
        "metadata": {"bsg.domain": "core"},
        "metadata_truncated": ["bsg.domain"],
    }


def test_as_dict_handles_dataclasses_dicts_and_unserializable_values() -> None:
    @dataclass
    class _Sample:
        path: Path
        values: Any

    payload = _Sample(path=Path("/tmp/x"), values=(n for n in range(2)))
    converted = common_mod._as_dict(payload)
    assert converted == {"path": "/tmp/x", "values": None}
    assert common_mod._as_dict({"a": 1}) == {"a": 1}
    assert common_mod._as_dict(object()) == {}
    assert common_mod._as_dict({"bad": object()}) == {}


def test_with_repo_lock_creates_parent_and_releases_lock(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    lock_path = common_mod._repo_lock_path(str(root))
    from batho.utils.file_io import InterProcessLock

    seen: list[Path] = []
    result = common_mod._with_repo_lock(
        str(root), lambda: (seen.append(lock_path), InterProcessLock.is_locked(lock_path))[1]
    )
    assert result is True
    assert seen == [lock_path]
    assert InterProcessLock.is_locked(lock_path) is False


def test_resolve_entity_id_exact_empty_and_dotted(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_reader = _FakeReader(pa.table({"entity_id": pa.array([], type=pa.string())}))
    assert common_mod._resolve_entity_id("anything", empty_reader) == []

    reader = _FakeReader(
        _agent_table([{"entity_id": "mod/f.py::main", "name": "main", "file_id": 1}])
    )
    assert common_mod._resolve_entity_id("mod/f.py::main", reader) == "mod/f.py::main"

    class _Resover:
        def resolve_dotted(self, dotted: str) -> str | None:
            return "mod/f.py::main" if dotted == "mod.f.main" else None

    monkeypatch.setattr(common_mod, "get_resolver", lambda _reader: _Resover())
    assert common_mod._resolve_entity_id("mod.f.main", reader) == "mod/f.py::main"
    assert common_mod._resolve_entity_id("mod.f.missing", reader) == []
    # reader is weak-referenceable so the resolver cache is safe
    assert ref(reader)() is reader


def test_resolve_entity_id_names_aliases_stubs_and_disambiguation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"entity_id": "f1::run", "name": "run", "entity_type": "FUNCTION", "file_id": 1},
        {"entity_id": "f2::run", "name": "run", "entity_type": "FUNCTION", "file_id": 2},
        {"entity_id": "f3::run", "name": "run_[01f6f3a]", "entity_type": "FUNCTION", "file_id": 3},
        {"entity_id": "f3::run.py", "name": "run_[01f6f3a]", "entity_type": "MODULE", "file_id": 3},
        {"entity_id": "unresolved:stub::missing", "name": "missing", "entity_type": "UNRESOLVED", "file_id": 0},
    ]
    reader = _FakeReader(_agent_table(rows))
    monkeypatch.setattr(
        common_mod,
        "file_paths_map",
        lambda _reader: {0: "stub.py", 1: "a.py", 2: "b.py", 3: "c.py"},
    )

    alias = common_mod._resolve_entity_id("run_[01f6f3a]", reader)
    assert alias == "f3::run"

    stub = common_mod._resolve_entity_id("missing", reader)
    assert stub == "unresolved:stub::missing"

    candidates = common_mod._resolve_entity_id("run", reader)
    assert isinstance(candidates, list)
    assert {c["entity_id"] for c in candidates} == {"f1::run", "f2::run"}
    assert all("score" in c for c in candidates)

    unique_reader = _FakeReader(
        _agent_table(
            [
                {"entity_id": "m::mod", "name": "mod", "entity_type": "MODULE"},
                {"entity_id": "m::mod#1", "name": "mod", "entity_type": "FUNCTION"},
            ]
        )
    )
    assert common_mod._resolve_entity_id("mod", unique_reader) == "m::mod#1"


def test_confine_decisions_path_accepts_agent_files_and_blocks_escape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    allowed = common_mod._confine_decisions_path(root, ".batho/agent/decisions/d.json")
    assert allowed == (root / ".batho/agent/decisions/d.json").resolve()
    absolute = str(allowed)
    assert common_mod._confine_decisions_path(root, absolute) == allowed

    for bad in (
        ".batho/agent/decisions",
        "../outside.json",
        ".batho/agent/other/d.json",
        "/etc/passwd",
    ):
        with pytest.raises(PathSecurityError):
            common_mod._confine_decisions_path(root, bad)


def test_changelog_with_paths_joins_only_missing_paths() -> None:
    reader = _FakeReader(
        pa.table({}),
        tracking={
            "a.py": {"file_id": 1},
            "b.py": {"file_id": 2},
        },
    )
    assert common_mod._changelog_with_paths(reader, []) == []
    with_paths = [{"file_path": "already.py", "file_id": 1}]
    assert common_mod._changelog_with_paths(reader, with_paths) is with_paths

    rows = [{"file_id": 1}, {"file_id": 2}, {"file_id": 99}]
    joined = common_mod._changelog_with_paths(reader, rows)
    assert [r["file_path"] for r in joined] == ["a.py", "b.py", ""]


def test_build_node_dict_simple_metadata_and_truncation() -> None:
    row = {
        "entity_id": "f::fn",
        "name": "fn",
        "entity_type": "FUNCTION",
        "file_id": 4,
        "start_line": 2,
        "end_line": 3,
        "metadata_json": '{"bsg.domain": "core", "long": "abcdefghij"}',
    }
    node = common_mod.build_node_dict_simple(row, {4: "f.py"})
    assert node == {
        "id": "f::fn",
        "name": "fn",
        "type": "FUNCTION",
        "file": "f.py",
        "start_line": 2,
        "end_line": 3,
    }
    with_meta = common_mod.build_node_dict_simple(
        row,
        {4: "f.py"},
        include_metadata=True,
        metadata_keys=["long"],
        max_metadata_value_chars=3,
    )
    assert with_meta["metadata"] == {"long": "abc…[truncated]"}
    assert with_meta["metadata_truncated"] == ["long"]
