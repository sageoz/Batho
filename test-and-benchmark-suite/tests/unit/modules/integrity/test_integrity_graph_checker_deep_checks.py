"""Unit coverage for GraphSyncChecker bundle-level and deep checks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pyarrow as pa
import pytest

from batho.modules.integrity import RepairResult, Severity
from batho.modules.integrity.checkers import graph_checker as graph_mod
from batho.modules.integrity.checkers.graph_checker import GraphSyncChecker
from batho.modules.integrity.models import CheckStatus, Issue


def _reader_with(table: pa.Table) -> MagicMock:
    reader = MagicMock()
    reader._get_table.return_value = table
    return reader


def test_duplicate_entity_ids_detects_and_reports_errors() -> None:
    db = MagicMock()
    db._reader = _reader_with(
        pa.table({"entity_id": ["a", "a", "b", "c", "c", "c"]})
    )
    checker = GraphSyncChecker(db, dry_run=True)
    issues = checker._check_duplicate_entity_ids()
    assert len(issues) == 1
    issue = issues[0]
    assert issue.type == "DUP_ENTITY_ID"
    assert issue.severity == Severity.ERROR
    assert issue.identifier == {"duplicate_ids": 2, "worst": 3}

    empty_db = MagicMock()
    empty_db._reader = _reader_with(pa.table({"entity_id": pa.array([], type=pa.string())}))
    assert GraphSyncChecker(empty_db, dry_run=True)._check_duplicate_entity_ids() == []

    broken = MagicMock()
    broken._reader._get_table.side_effect = RuntimeError("no table")
    err_issues = GraphSyncChecker(broken, dry_run=True)._check_duplicate_entity_ids()
    assert err_issues[0].type == "graph_check_error"
    assert "no table" in err_issues[0].description


def test_stub_target_stub_detects_self_and_stub_targets() -> None:
    rows = [
        {
            "entity_id": "unresolved:a",
            "metadata_json": json.dumps({"resolved_target_id": "unresolved:a"}),
        },
        {
            "entity_id": "unresolved:b",
            "metadata_json": json.dumps({"resolved_target_id": "unresolved:c"}),
        },
        {"entity_id": "unresolved:bad", "metadata_json": "{not-json"},
        {"entity_id": "unresolved:none", "metadata_json": json.dumps({})},
        {"entity_id": "real", "metadata_json": json.dumps({"resolved_target_id": "unresolved:c"})},
    ]
    db = MagicMock()
    db._reader = _reader_with(
        pa.table(
            {
                "entity_id": [r["entity_id"] for r in rows],
                "metadata_json": [r["metadata_json"] for r in rows],
            }
        )
    )
    checker = GraphSyncChecker(db, dry_run=True)
    issues = checker._check_stub_target_stub()
    assert len(issues) == 1
    assert issues[0].type == "STUB_TARGET_STUB"
    assert issues[0].identifier == {"self": 1, "stub": 1}

    no_meta = MagicMock()
    no_meta._reader = _reader_with(pa.table({"entity_id": ["unresolved:a"]}))
    assert GraphSyncChecker(no_meta, dry_run=True)._check_stub_target_stub() == []

    broken = MagicMock()
    broken._reader._get_table.side_effect = RuntimeError("boom")
    err_issues = GraphSyncChecker(broken, dry_run=True)._check_stub_target_stub()
    assert err_issues[0].type == "graph_check_error"
    assert "boom" in err_issues[0].description


def test_arrow_entity_sync_deep_check(tmp_path: Path) -> None:
    entities_file = tmp_path / "entities.ipc"
    entities_file.write_bytes(b"x")
    store = SimpleNamespace(
        entities_path=entities_file,
        get_entity_val=lambda key: {"k1": "e1", "k2": "e2"}.get(key),
    )
    read_ipc = lambda _path: pa.table(
        {
            "file_path": ["a.py", "a.py", "b.py"],
            "entity_key": ["k1", "k2", "k3"],
        }
    )

    db = MagicMock()
    db.get_latest_run_id.return_value = "run-1"
    db.get_run_internal_id.return_value = 1
    db.get_file_artifacts.return_value = [
        {"file_path": "a.py", "graph": {"entities": [{"id": "e1"}]}},
        {"file_path": "b.py", "graph": {"entities": []}},
    ]
    checker = GraphSyncChecker(db, dry_run=True, deep=True)
    issues = checker._check_arrow_entity_sync(store, read_ipc)
    assert len(issues) == 1
    assert issues[0].type == "graph_index_desync"
    assert issues[0].identifier == {"file_path": "a.py"}

    db.get_latest_run_id.return_value = None
    assert checker._check_arrow_entity_sync(store, read_ipc) == []
    db.get_latest_run_id.return_value = "run-1"
    db.get_run_internal_id.return_value = None
    assert checker._check_arrow_entity_sync(store, read_ipc) == []

    missing = SimpleNamespace(entities_path=tmp_path / "missing.ipc", get_entity_val=lambda _k: None)
    assert checker._check_arrow_entity_sync(missing, read_ipc) == []


def test_run_repairs_and_error_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MagicMock()
    db._repo_root = tmp_path
    db._reader.return_value = None
    db._reader = _reader_with(pa.table({"entity_id": pa.array([], type=pa.string())}))
    checker = GraphSyncChecker(db, dry_run=False, deep=False)

    issue = Issue(
        type="resolvable_dangling_reference",
        severity=Severity.WARNING,
        table="dangling_references",
        repair_strategy="resolve_dangling",
    )
    monkeypatch.setattr(checker, "_check_duplicate_entity_ids", lambda: [])
    monkeypatch.setattr(checker, "_check_stub_target_stub", lambda: [])
    monkeypatch.setattr(
        "batho.modules.integrity.checkers.graph_checker.GraphRepairer",
        lambda _db: SimpleNamespace(
            repair=lambda i: RepairResult(issue=i, success=True, rows_affected=1)
        ),
    )
    report = checker.run()
    assert report.phase == "graph"
    assert report.status == CheckStatus.PASSED
    # inject an issue that requires repair to exercise repairs + FIXED branch
    checker2 = GraphSyncChecker(db, dry_run=False, deep=False)
    monkeypatch.setattr(checker2, "_check_duplicate_entity_ids", lambda: [issue])
    monkeypatch.setattr(checker2, "_check_stub_target_stub", lambda: [])
    monkeypatch.setattr(
        checker2,
        "repairer",
        SimpleNamespace(
            repair=lambda i: RepairResult(issue=i, success=True, rows_affected=1)
        ),
    )
    fixed_report = checker2.run()
    assert fixed_report.status == CheckStatus.FIXED
    assert len(fixed_report.repairs) == 1

    # exception while loading config/store records graph_check_error
    checker3 = GraphSyncChecker(db, dry_run=True, deep=False)
    monkeypatch.setattr(checker3, "_check_duplicate_entity_ids", lambda: [])
    monkeypatch.setattr(checker3, "_check_stub_target_stub", lambda: [])
    monkeypatch.setattr(
        graph_mod,
        "GraphRepairer",
        lambda _db: SimpleNamespace(repair=lambda i: RepairResult(issue=i, success=False)),
    )
    import batho.core.config.loader as loader_mod

    monkeypatch.setattr(
        loader_mod,
        "_get_config_cached_for_root",
        lambda _root: (_ for _ in ()).throw(RuntimeError("cfg boom")),
    )
    err_report = checker3.run()
    assert err_report.status == CheckStatus.FAILED
    assert any(i.type == "graph_check_error" for i in err_report.issues)
