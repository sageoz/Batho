"""Unit coverage for merged batho_changes normalization and community impact."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pytest

from batho.mcp.merged import changes as changes_mod


class _EmptyTable:
    schema = SimpleNamespace(names=[])

    def to_pylist(self):
        return []


class _RaisingTable:
    schema = SimpleNamespace(names=["run_uuid", "entity_id", "change_kind"])
    num_rows = 1

    def to_pylist(self):
        raise RuntimeError("read failed")


def test_changed_fields_and_run_normalization() -> None:
    assert changes_mod._normalize_changed_fields(None) == []
    assert changes_mod._normalize_changed_fields("   ") == []
    assert changes_mod._normalize_changed_fields("name") == ["name"]
    assert changes_mod._normalize_changed_fields('["a", "b"]') == ["a", "b"]
    assert changes_mod._normalize_changed_fields('{"z": 1, "a": 2}') == ["a", "z"]
    assert changes_mod._normalize_changed_fields("{bad") == ["{bad"]
    assert changes_mod._normalize_changed_fields(["a", None, "", '["b"]', 2, "[bad"]) == [
        "a",
        "b",
        "2",
        "[bad",
    ]
    assert changes_mod._normalize_changed_fields({"b": 1}) == ["b"]
    assert changes_mod._normalize_changed_fields(5) == ["5"]
    assert changes_mod._normalize_changed_fields({1, 2}) == ["1", "2"]

    assert changes_mod._run_type("plugins_apply_abc") == "plugins_apply"
    assert changes_mod._run_type("patch_2026") == "patch"
    assert changes_mod._run_type("standalone") == "unknown"
    normalized = changes_mod._normalize_run(
        {
            "run_uuid": "patch_1",
            "started_at": "2026-01-01",
            "status": "complete",
            "git_commit": 123,
            "git_branch": None,
            "entity_count": "7",
        }
    )
    assert normalized["git_commit"] == "123"
    assert normalized["git_branch"] is None
    assert normalized["entity_count"] == 7
    assert normalized["rel_count"] == 0


def test_runs_and_changelog_loaders_handle_missing_and_errors() -> None:
    assert changes_mod._load_runs(SimpleNamespace(dummy=1)) == ([], False)
    reader = MagicMock()
    reader.read_table.return_value = _RaisingTable()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        changes_mod, "safe_table", lambda _reader, _name: _RaisingTable()
    )
    assert changes_mod._load_runs(reader) == ([], False)
    assert changes_mod._load_changelog(reader) == ([], False)
    monkeypatch.setattr(
        changes_mod,
        "safe_table",
        lambda _reader, _name: SimpleNamespace(
            schema=SimpleNamespace(names=["entity_id"]), num_rows=0
        ),
    )
    assert changes_mod._load_changelog(reader) == ([], False)
    assert changes_mod._load_runs(SimpleNamespace()) == ([], False)
    monkeypatch.undo()

    runs = [{"run_uuid": f"r{i}"} for i in range(7)]
    assert changes_mod._recent_run_ids(runs) == ["r6", "r5", "r4", "r3", "r2"]
    assert changes_mod._recent_run_ids([{"run_uuid": None}]) == []


def test_select_runs_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [{"run_uuid": "build_1"}, {"run_uuid": "patch_1"}, {"run_uuid": "patch_2"}]
    reader = SimpleNamespace()

    selected, error, note = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id="patch_1", since=None, to_run_id=None
    )
    assert selected == [runs[1]] and error is None and note is None

    _, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id="missing", since=None, to_run_id=None
    )
    assert error is not None and "Unknown run_id" in error.structured_content["message"]
    _, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since="missing", to_run_id=None
    )
    assert error is not None and "Unknown since" in error.structured_content["message"]
    _, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since=None, to_run_id="missing"
    )
    assert error is not None and "Unknown to_run_id" in error.structured_content["message"]

    _, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since="patch_2", to_run_id="build_1"
    )
    assert error is not None and "Empty run range" in error.structured_content["message"]

    selected, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since="patch_1", to_run_id=None
    )
    assert selected == runs[1:] and error is None
    selected, error, _ = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since=None, to_run_id="patch_1"
    )
    assert selected == runs[:2] and error is None

    empty_selected, error, note = changes_mod._select_runs(
        reader=reader, runs_raw=[], run_id=None, since=None, to_run_id=None
    )
    assert empty_selected == [] and error is None and note is None

    monkeypatch.setattr(changes_mod, "find_latest_patch_run", lambda _reader: None)
    assert changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since=None, to_run_id=None
    )[0] == []

    monkeypatch.setattr(changes_mod, "find_latest_patch_run", lambda _reader: "patch_2")
    selected, error, note = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since=None, to_run_id=None
    )
    assert selected == [runs[2]] and error is None and note is None

    monkeypatch.setattr(changes_mod, "find_latest_patch_run", lambda _reader: "ghost")
    selected, error, note = changes_mod._select_runs(
        reader=reader, runs_raw=runs, run_id=None, since=None, to_run_id=None
    )
    assert selected == [] and error is None
    assert note == "latest_patch_run_not_in_runs_table"


def test_file_paths_change_normalization_and_sort_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert changes_mod._load_file_paths(SimpleNamespace(artifact_dir="/x")) == {}
    monkeypatch.setattr(
        changes_mod,
        "file_paths_map",
        lambda _reader: {1: "a.py"},
    )
    assert changes_mod._load_file_paths(SimpleNamespace()) == {1: "a.py"}
    paths = {1: "a.py"}
    assert changes_mod._change_path({"file_path": "explicit.py"}, paths) == "explicit.py"
    assert changes_mod._change_path({"file_id": 1}, paths) == "a.py"
    assert changes_mod._change_path({"file_id": [1]}, paths) == ""
    assert changes_mod._change_path({}, paths) == ""

    change = changes_mod._normalize_change(
        {
            "run_uuid": "r1",
            "file_id": 1,
            "entity_id": "e1",
            "entity_name": "fn",
            "entity_type": "FUNCTION",
            "change_kind": "modified",
            "changed_fields": '["name"]',
            "old_hash": "h1",
            "new_hash": None,
        },
        paths,
    )
    assert change["file_path"] == "a.py"
    assert change["changed_fields"] == ["name"]
    assert changes_mod._change_sort_key(change, {"r1": 0}) < changes_mod._change_sort_key(
        {**change, "run_uuid": "r2"}, {"r1": 0}
    )
    assert changes_mod._change_sort_key({**change, "old_hash": None}, {"r1": 0}) < changes_mod._change_sort_key(
        change, {"r1": 0}
    )


def test_load_communities_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = SimpleNamespace(artifact_dir=str(tmp_path))
    table = pa.table({"community_id": [1], "member_entity_ids": [["e1"]]})
    monkeypatch.setattr(changes_mod, "safe_table", lambda _r, _n: table)
    assert changes_mod._load_communities(reader) == [
        {"community_id": 1, "member_entity_ids": ["e1"]}
    ]

    bad_table = _RaisingTable()
    monkeypatch.setattr(changes_mod, "safe_table", lambda _r, _n: bad_table)
    assert changes_mod._load_communities(reader) is None

    empty_payload = SimpleNamespace(
        schema=SimpleNamespace(names=["community_id"]),
        num_rows=2,
        to_pylist=lambda: [],
    )
    monkeypatch.setattr(changes_mod, "safe_table", lambda _r, _n: empty_payload)
    assert changes_mod._load_communities(reader) is None

    monkeypatch.setattr(changes_mod, "safe_table", lambda _r, _n: _EmptyTable())
    # artifact_dir missing -> None
    assert changes_mod._load_communities(SimpleNamespace()) is None
    # artifact_dir not a dir -> None
    missing = SimpleNamespace(artifact_dir=str(tmp_path / "missing"))
    assert changes_mod._load_communities(missing) is None
    # manager has no active communities -> None
    import batho.modules.storage.arrow_bundle.manager as manager_mod

    monkeypatch.setattr(
        manager_mod,
        "BathoBundleManager",
        lambda _dir: SimpleNamespace(active_path=lambda _name: None),
    )
    assert changes_mod._load_communities(reader) is None
    # load_communities returns non-list / no dict rows / raises
    monkeypatch.setattr(
        manager_mod,
        "BathoBundleManager",
        lambda _dir: SimpleNamespace(active_path=lambda _name: "communities.ipc"),
    )
    monkeypatch.setattr(changes_mod, "load_communities", lambda _dir: {"x": 1})
    assert changes_mod._load_communities(reader) is None
    monkeypatch.setattr(changes_mod, "load_communities", lambda _dir: [1, 2])
    assert changes_mod._load_communities(reader) is None
    monkeypatch.setattr(changes_mod, "load_communities", lambda _dir: [{"a": 1}])
    assert changes_mod._load_communities(reader) == [{"a": 1}]
    monkeypatch.setattr(
        changes_mod,
        "load_communities",
        lambda _dir: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert changes_mod._load_communities(reader) is None


def test_affected_communities_edge_cases() -> None:
    assert changes_mod._affected_communities([], set()) == []
    rows = [
        {"community_id": 1, "parent_id": "bad", "member_entity_ids": ["e1"], "label": "one"},
        {"community_id": 2, "parent_id": 1, "member_entity_ids": ["e1"]},
        {"community_id": 3, "absorbed_into": 1, "member_entity_ids": ["e1"]},
        {"community_id": None, "member_entity_ids": ["e1"]},
        {"community_id": "bad", "member_entity_ids": ["e1"]},
        {"community_id": 4, "member_entity_ids": "not-a-list"},
        {"community_id": 5, "member_entity_ids": [None, "e2"], "label": None},
        {"community_id": 6, "member_entity_ids": ["e9"], "label": "other"},
    ]
    affected = changes_mod._affected_communities(rows, {"e1"})
    assert affected == [
        {"community_id": 2, "label": "community-2", "changed_entity_count": 1},
    ]
    affected2 = changes_mod._affected_communities(rows, {"e2"})
    assert affected2 == [{"community_id": 5, "label": "community-5", "changed_entity_count": 1}]
    # child community 1 has parent 1 -> skipped; but its parent_id "bad" doesn't matter
    rows2 = [
        {"community_id": 2, "parent_id": 1, "member_entity_ids": ["e1"]},
        {"community_id": 1, "parent_id": None, "member_entity_ids": ["e1"]},
    ]
    assert changes_mod._affected_communities(rows2, {"e1"}) == [
        {"community_id": 2, "label": "community-2", "changed_entity_count": 1}
    ]


def test_render_markdown_branches() -> None:
    structured = {
        "runs": [
            {
                "run_uuid": "r1",
                "run_type": "patch",
                "status": "completed",
                "started_at": "t",
                "git_commit": None,
                "git_branch": None,
                "entity_count": 1,
                "rel_count": 2,
                "file_count": 3,
            },
            {
                "run_uuid": "r2",
                "run_type": "build",
                "status": "completed",
                "started_at": "t",
                "git_commit": "abc",
                "git_branch": "main",
                "entity_count": 1,
                "rel_count": 2,
                "file_count": 3,
            },
        ],
        "changes": [
            {
                "run_uuid": "r1",
                "file_path": "a.py",
                "entity_id": "e1",
                "entity_name": "fn",
                "entity_type": "FUNCTION",
                "change_kind": "modified",
                "changed_fields": ["name"],
                "old_hash": "old",
                "new_hash": "new",
            }
        ],
        "stats": {
            "total": 1,
            "by_change_kind": {"modified": 1},
            "by_entity_type": {"FUNCTION": 1},
        },
        "affected_communities": [],
        "summary_only": False,
        "meta": {"repo": "r", "artifact_generation": 1, "resolved_via": "explicit"},
    }
    detailed = changes_mod._render_markdown(structured, "detailed")
    assert "(commit: N/A, branch: N/A" in detailed
    assert "Changed: name" in detailed
    assert "Hash: old → new" in detailed
    concise = changes_mod._render_markdown(structured, "concise")
    assert "(commit: abc)" in concise
    assert "Changed:" not in concise

    summary = {**structured, "summary_only": True, "meta": {**structured["meta"], "communities_unavailable": True}}
    summary.pop("changes")
    out = changes_mod._render_markdown(summary, "concise")
    assert "(omitted; summary_only=true)" in out
    assert "(communities table unavailable)" in out

    no_runs = {
        **structured,
        "runs": [],
        "changes": [],
        "affected_communities": [{"community_id": 1, "label": "c", "changed_entity_count": 2}],
        "stats": {"total": 0, "by_change_kind": {}, "by_entity_type": {}},
    }
    text = changes_mod._render_markdown(no_runs, "concise")
    assert "- (none)" in text and "### Changes (0)" in text
    assert "[1] c — 2 changed entities" in text
    assert "### Affected Communities" in text
