"""Unit coverage for merged batho_entity resolution and section helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pytest

from batho.mcp.merged import entity as entity_mod


def _agent_table(rows: list[dict]) -> pa.Table:
    return pa.Table.from_pylist(
        [
            {
                "entity_id": r.get("entity_id", ""),
                "name": r.get("name", ""),
                "entity_type": r.get("entity_type", "FUNCTION"),
                "file_id": r.get("file_id", -1),
                "start_line": r.get("start_line", 1),
                "end_line": r.get("end_line", 2),
                "metadata_json": json.dumps(r.get("metadata", {})),
                "signature": r.get("signature"),
            }
            for r in rows
        ]
    )


def test_rank_nearest_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = pa.table({"entity_id": pa.array([], type=pa.string()), "name": pa.array([], type=pa.string())})
    assert entity_mod._rank_nearest(empty, "x", {}) == []
    assert entity_mod._rank_nearest(empty, "  ", {}) == []
    no_name = pa.table({"other": ["x"]})
    assert entity_mod._rank_nearest(no_name, "x", {}) == []

    table = _agent_table(
        [
            {"entity_id": "f::main", "name": "main", "file_id": 1},
            {"entity_id": "unresolved::main", "name": "main", "file_id": 1},
            {"entity_id": "f::main_loop", "name": "main_loop", "file_id": 1},
            {"entity_id": "f::domain", "name": "domain", "file_id": 1},
            {"entity_id": "f::close", "name": "mian", "file_id": 1},
        ]
    )
    paths = {1: "a.py"}
    exact = entity_mod._rank_nearest(table, "main", paths)
    assert exact[0]["entity_id"] == "f::main"
    assert all(c["entity_id"] != "unresolved::main" for c in exact)

    # stub query includes unresolved rows
    stub = entity_mod._rank_nearest(table, "unresolved::main", paths, is_id=True)
    assert any(c["entity_id"] == "unresolved::main" for c in stub)

    # dotted tail matching
    dotted = entity_mod._rank_nearest(table, "pkg.mod.main_loop", paths)
    assert dotted[0]["entity_id"] == "f::main_loop"

    # fuzzy only when substring mask finds nothing
    fuzzy = entity_mod._rank_nearest(table, "mian", paths)
    assert fuzzy and fuzzy[0]["entity_id"] == "f::close"
    assert entity_mod._rank_nearest(table, "zzzzzz", paths) == []

    # failing filter path falls back safely
    broken = MagicMock()
    broken.num_rows = 1
    broken.schema = SimpleNamespace(names=["entity_id", "name"])
    broken.filter.side_effect = RuntimeError("filter boom")
    broken.to_pylist.return_value = []
    assert entity_mod._rank_nearest(broken, "x", {}) == []

    # score_hit failure doesn't abort ranking
    monkeypatch.setattr(
        entity_mod, "score_hit", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("score"))
    )
    assert entity_mod._rank_nearest(table, "main_loop", paths)


def test_resolve_entity_row_branches() -> None:
    missing_cols = pa.table({"entity_id": ["e1"]})
    assert entity_mod._resolve_entity_row(
        missing_cols, {}, entity_id="e1", name=None, file_path=None
    )[1] is not None

    table = _agent_table(
        [
            {"entity_id": "f::run", "name": "run", "file_id": 1},
            {"entity_id": "f::run#2", "name": "run", "file_id": 2},
            {"entity_id": "unresolved::sym", "name": "sym", "file_id": 1},
            {"entity_id": "real::sym", "name": "sym", "file_id": 1},
        ]
    )
    paths = {1: "a.py", 2: "b.py"}
    row, err = entity_mod._resolve_entity_row(
        table, paths, entity_id="f::run", name=None, file_path=None
    )
    assert row and row["entity_id"] == "f::run" and err is None

    _, err = entity_mod._resolve_entity_row(
        table, paths, entity_id="missing", name=None, file_path=None
    )
    assert err is not None
    assert err.structured_content["details"]["code"] == "ENTITY_NOT_FOUND"

    row, err = entity_mod._resolve_entity_row(
        table, paths, entity_id=None, name="sym", file_path=None
    )
    assert row and row["entity_id"] == "real::sym"

    # scope narrows ambiguous exact names
    row, err = entity_mod._resolve_entity_row(
        table, paths, entity_id=None, name="run", file_path="./b.py"
    )
    assert row and row["entity_id"] == "f::run#2"

    _, err = entity_mod._resolve_entity_row(
        table, paths, entity_id=None, name="run", file_path=None
    )
    assert err is not None
    assert err.structured_content["details"]["code"] == "AMBIGUOUS_ENTITY"
    assert len(err.structured_content["details"]["candidates"]) == 2

    _, err = entity_mod._resolve_entity_row(
        table, paths, entity_id=None, name="ru", file_path=None
    )
    assert err is not None
    assert err.structured_content["details"]["code"] == "ENTITY_NOT_FOUND"

    broken = MagicMock()
    broken.schema = SimpleNamespace(names=["entity_id", "name"])
    broken.filter.side_effect = RuntimeError("boom")
    broken.num_rows = 1
    _, err = entity_mod._resolve_entity_row(
        broken, {}, entity_id="e1", name=None, file_path=None
    )
    assert err is not None


def test_collect_edges_stub_normalization_and_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_reader = SimpleNamespace(read_table=lambda _n: pa.table({}))
    assert entity_mod._collect_edges(
        empty_reader, "e1", {}, relation_direction="both", relation_types=None
    ) == ([], False, 0)

    bad_schema = SimpleNamespace(read_table=lambda _n: pa.table({"src": ["a"]}))
    assert entity_mod._collect_edges(
        bad_schema, "e1", {}, relation_direction="both", relation_types=None
    ) == ([], False, 0)

    rel_table = pa.Table.from_pylist(
        [
            {"source_id": "e1", "target_id": "t1", "relation_type": "CALLS", "metadata_json": "{}"},
            {"source_id": "t2", "target_id": "e1", "relation_type": "IMPORTS", "metadata_json": "bad-json"},
            {"source_id": "e1", "target_id": "stub-1", "relation_type": "READS", "metadata_json": json.dumps({"k": 1})},
            {"source_id": "e1", "target_id": "t3", "relation_type": "RATIONALE_FOR", "metadata_json": None},
        ]
    )
    reader = SimpleNamespace(read_table=lambda _n: rel_table)

    class _Resolver:
        def stub_refs_for(self, _eid):
            return ["stub-1"]

    import batho.mcp.entity_resolution as resolution_mod

    monkeypatch.setattr(resolution_mod, "get_resolver", lambda _r: _Resolver())
    monkeypatch.setattr(entity_mod, "MAX_EDGES", 2)
    edges, truncated, total = entity_mod._collect_edges(
        reader, "e1", {}, relation_direction="outgoing", relation_types=None
    )
    assert truncated is True and total == 3 and len(edges) == 2

    edges, _, total = entity_mod._collect_edges(
        reader, "e1", {}, relation_direction="incoming", relation_types=["IMPORTS"]
    )
    assert total == 1 and edges[0]["relation_type"] == "IMPORTS"

    edges, _, _ = entity_mod._collect_edges(
        reader, "e1", {}, relation_direction="both", relation_types=["CALLS", "READS"]
    )
    read_edge = next(e for e in edges if e["relation_type"] == "READS")
    assert read_edge["target"] == "e1"
    assert read_edge["metadata"]["via_stub"] is True

    # resolver failure is tolerated
    monkeypatch.setattr(
        resolution_mod,
        "get_resolver",
        lambda _r: (_ for _ in ()).throw(RuntimeError("no resolver")),
    )
    edges, _, _ = entity_mod._collect_edges(
        reader, "e1", {}, relation_direction="both", relation_types=None
    )
    assert edges


def test_lookup_community_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows_table = SimpleNamespace(
        num_rows=7,
        to_pylist=lambda: [
            {
                "community_id": 2,
                "parent_id": None,
                "level": 1,
                "member_entity_ids": ["e1"],
                "label": None,
                "label_source": "model",
                "label_model": "m1",
                "is_singleton": True,
            },
            {
                "community_id": 1,
                "parent_id": 1,
                "level": 0,
                "member_entity_ids": ["e1"],
                "label": "parent",
            },
            {"community_id": 3, "absorbed_into": 2, "member_entity_ids": ["e1"]},
            {"community_id": None, "member_entity_ids": ["e1"]},
            {"community_id": "bad", "member_entity_ids": ["e1"]},
            {"community_id": 4, "member_entity_ids": ["other"]},
        ],
    )
    reader = SimpleNamespace(
        read_table=lambda _name: rows_table, artifact_dir=str(tmp_path)
    )
    monkeypatch.setattr(entity_mod, "safe_table", lambda _r, _n: rows_table)
    result = entity_mod._lookup_community(reader, "e1")
    assert result is not None
    assert result["community_id"] == 2
    assert result["label_source"] == "model"
    assert result["label_model"] == "m1"
    assert result["is_singleton"] is True

    monkeypatch.setattr(entity_mod, "safe_table", lambda _r, _n: pa.table({}))
    monkeypatch.setattr(entity_mod, "load_communities", lambda _d: [])
    assert entity_mod._lookup_community(
        SimpleNamespace(read_table=lambda _n: pa.table({}), artifact_dir=str(tmp_path)), "e1"
    ) is None

    empty_reader = SimpleNamespace(
        read_table=lambda _n: SimpleNamespace(num_rows=0),
        artifact_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        entity_mod, "safe_table", lambda _r, _n: SimpleNamespace(num_rows=0)
    )
    monkeypatch.setattr(entity_mod, "load_communities", lambda _d: [{"community_id": 1, "member_entity_ids": ["e1"]}])
    fallback = entity_mod._lookup_community(empty_reader, "e1")
    assert fallback is not None and fallback["community_id"] == 1

    broken_reader = SimpleNamespace(
        read_table=lambda _n: SimpleNamespace(num_rows=1, to_pylist=lambda: []),
        artifact_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        entity_mod,
        "safe_table",
        lambda _r, _n: SimpleNamespace(num_rows=1, to_pylist=lambda: []),
    )
    monkeypatch.setattr(
        entity_mod,
        "load_communities",
        lambda _d: (_ for _ in ()).throw(RuntimeError("load fail")),
    )
    assert entity_mod._lookup_community(broken_reader, "e1") is None


def test_history_and_delta_rows_error_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _HistoryReader:
        artifact_dir = "/tmp"

        def get_file_node_history(self, _eid):
            raise RuntimeError("history fail")

        def read_table(self, _name):
            return pa.Table.from_pylist(
                [
                    {
                        "entity_id": "e1",
                        "run_uuid": "r1",
                        "file_id": 1,
                        "file_path": None,
                        "change_kind": "added",
                    },
                    {
                        "entity_id": "e1",
                        "run_uuid": "r2",
                        "file_path": "b.py",
                        "change_kind": "modified",
                    },
                ]
            )

        def get_all_runs(self):
            raise RuntimeError("runs fail")

        def get_file_changelog_raw(self, since_run_uuid=None):
            raise RuntimeError("delta fail")

    reader = _HistoryReader()
    history = entity_mod._history_rows(reader, "e1", {1: "a.py"})
    assert len(history) == 2
    assert history[0]["file_path"] == "b.py"
    assert history[1]["file_path"] == "a.py"

    # no fallback table rows
    class _NoRows(_HistoryReader):
        def read_table(self, _name):
            return pa.table({})

    assert entity_mod._history_rows(_NoRows(), "e1", {}) == []

    # filter failure inside fallback returns []
    class _FilterFail:
        artifact_dir = "/tmp"

        def get_file_node_history(self, _eid):
            raise RuntimeError("history fail")

        def read_table(self, _name):
            return pa.Table.from_pylist([{"entity_id": "e1"}])

    def _filter_boom(*_args, **_kwargs):
        raise RuntimeError("filter fail")

    monkeypatch.setattr(entity_mod, "pc", SimpleNamespace(equal=_filter_boom))
    assert entity_mod._history_rows(_FilterFail(), "e1", {}) == []
    monkeypatch.undo()

    monkeypatch.setattr(
        entity_mod, "find_latest_patch_run", lambda _r: (_ for _ in ()).throw(RuntimeError("lookup"))
    )
    assert entity_mod._delta_rows(reader, "e1", {}) == []
    monkeypatch.setattr(entity_mod, "find_latest_patch_run", lambda _r: None)
    assert entity_mod._delta_rows(reader, "e1", {}) == []
    monkeypatch.setattr(entity_mod, "find_latest_patch_run", lambda _r: "patch_1")
    assert entity_mod._delta_rows(reader, "e1", {}) == []

    class _DeltaReader:
        def get_file_changelog_raw(self, since_run_uuid=None):
            return [
                {"entity_id": "other", "run_uuid": "r1"},
                {"entity_id": "e1", "run_uuid": "r1", "file_id": 1, "change_kind": "added"},
                {"entity_id": "e1", "run_uuid": "r2", "file_path": "x.py", "change_kind": "modified"},
            ]

    delta = entity_mod._delta_rows(_DeltaReader(), "e1", {1: "a.py"})
    assert len(delta) == 2
    assert delta[0]["run_uuid"] == "r2"
    assert delta[1]["file_path"] == "a.py"


def test_render_markdown_all_optional_sections() -> None:
    node = {
        "id": "e1",
        "name": "fn",
        "type": "FUNCTION",
        "file": "a.py",
        "start_line": 3,
        "signature": "def fn()",
        "fqn": "pkg.fn",
        "metadata": {"k": "v"},
        "source": {"raw_content": "def fn(): pass", "truncated": True, "original_chars": 100},
    }
    edges = [
        {"relation_type": "CALLS", "source": "e1", "target": f"t{i}"} for i in range(12)
    ]
    community = {
        "community_id": 1,
        "label": "core",
        "level": 0,
        "is_singleton": False,
        "label_source": "llm",
        "label_model": "model-x",
    }
    history = [{"change_kind": "added", "run_uuid": "r1", "entity_name": "fn"}]
    delta = [{"change_kind": "modified", "run_uuid": "r2", "entity_name": "fn"}]
    citations = [{"file": "a.py", "start_line": 3, "end_line": 5, "entity_id": "e1"}]
    detailed = entity_mod._render_markdown(
        node,
        edges,
        True,
        community,
        history,
        delta,
        citations,
        include_source=True,
        response_format="detailed",
    )
    assert "Signature:" in detailed and "FQN:" in detailed and "Metadata:" in detailed
    assert "Source truncated from 100 chars." in detailed
    assert "Truncated at" in detailed
    assert "Label source: llm / model: model-x" in detailed
    assert "### History (1)" in detailed and "### Delta (1)" in detailed

    concise = entity_mod._render_markdown(
        {**node, "source": None, "signature": None, "fqn": None, "metadata": {}},
        edges,
        False,
        None,
        [],
        [],
        citations,
        include_source=True,
        response_format="concise",
    )
    assert "Source unavailable." in concise
    assert "more (structured payload carries all)" in concise
    assert "No community." in concise
    assert "### History" not in concise and "### Delta" not in concise

    no_edges = entity_mod._render_markdown(
        {"id": "e2", "name": "f", "type": "FUNCTION", "file": "b.py"},
        [],
        False,
        None,
        [],
        [],
        [],
        include_source=False,
        response_format="concise",
    )
    assert "No relations." in no_edges
    assert "Lines:" not in no_edges
