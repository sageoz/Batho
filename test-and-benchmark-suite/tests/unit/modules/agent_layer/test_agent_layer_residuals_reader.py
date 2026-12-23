"""Tests for the tolerant residual registry reader (task-57 / Spec 02 ME-5)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from batho.modules.agent_layer.residuals import (
    MAX_RESIDUALS_BYTES,
    RESIDUALS_SCHEMA,
    read_residuals,
    residuals_path,
    validate_residuals_document,
)


def _valid_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": "gap",
        "ref": "noise-paths",
        "reason": "infeasible below threshold",
        "ownership": "NeedsEngineChange",
        "session": "run-1",
    }
    entry.update(overrides)
    return entry


def _valid_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema": RESIDUALS_SCHEMA,
        "updated_at": "2026-12-19T00:00:00+00:00",
        "session": "run-1",
        "residuals": [_valid_entry()],
    }
    document.update(overrides)
    return document


def _write_residuals(root: Path, content: str | bytes) -> Path:
    path = residuals_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _snapshot(root: Path) -> dict[str, tuple[str, bytes | int, int]]:
    snapshot: dict[str, tuple[str, bytes | int, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        stat = path.stat()
        if path.is_file():
            snapshot[rel] = ("file", path.read_bytes(), stat.st_mtime_ns)
        elif path.is_dir():
            snapshot[rel] = ("dir", stat.st_mode, stat.st_mtime_ns)
    return snapshot


def test_residuals_schema_constant() -> None:
    assert RESIDUALS_SCHEMA == "batho.refinement_residuals.v1"


def test_absent_file_returns_exact_shape_and_does_not_write(tmp_path: Path) -> None:
    before = _snapshot(tmp_path)
    result = read_residuals(tmp_path)
    assert result == {"present": False, "schema": None, "residuals": [], "warnings": []}
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / ".batho").exists()


def test_legacy_top_level_list_read_entries_with_warning(tmp_path: Path) -> None:
    entries = [
        _valid_entry(),
        {"id": "old-style", "kind": "infeasible_gap", "summary": "keep me"},
    ]
    _write_residuals(tmp_path, json.dumps(entries))
    result = read_residuals(tmp_path)
    assert result["present"] is True
    assert result["schema"] == "legacy"
    assert result["residuals"] == entries
    assert result["warnings"]
    assert any("legacy" in warning.lower() for warning in result["warnings"])


def test_legacy_unversioned_dict_read_entries_with_warning(tmp_path: Path) -> None:
    entries = [{"kind": "dead-rule", "ref": "old.yaml", "reason": "kept"}]
    document = {"updated_at": "2026-12-19T00:00:00+00:00", "residuals": entries}
    _write_residuals(tmp_path, json.dumps(document))
    result = read_residuals(tmp_path)
    assert result["present"] is True
    assert result["schema"] == "legacy"
    assert result["residuals"] == entries
    assert result["warnings"]
    assert any("legacy" in warning.lower() for warning in result["warnings"])


def test_valid_v1_document_reads_residuals_without_warnings(tmp_path: Path) -> None:
    document = _valid_document(
        residuals=[
            _valid_entry(),
            _valid_entry(
                kind="apply-only-rule", ref="rule.yaml", ownership="NeedsData"
            ),
        ]
    )
    _write_residuals(tmp_path, json.dumps(document))
    before = _snapshot(tmp_path)
    result = read_residuals(tmp_path)
    assert result == {
        "present": True,
        "schema": RESIDUALS_SCHEMA,
        "residuals": document["residuals"],
        "warnings": [],
    }
    assert _snapshot(tmp_path) == before


def test_malformed_json_returns_invalid_with_warning_and_no_raise(
    tmp_path: Path,
) -> None:
    _write_residuals(tmp_path, "{not valid json")
    result = read_residuals(tmp_path)
    assert result["present"] is True
    assert result["schema"] == "invalid"
    assert result["residuals"] == []
    assert result["warnings"]


def test_wrong_types_return_invalid_with_warnings(tmp_path: Path) -> None:
    cases: list[Any] = [
        "just a string",
        42,
        None,
        {
            "schema": RESIDUALS_SCHEMA,
            "updated_at": "x",
            "session": "s",
            "residuals": "nope",
        },
        {
            "schema": RESIDUALS_SCHEMA,
            "updated_at": "x",
            "session": "s",
            "residuals": ["nope"],
        },
        {"schema": 123, "residuals": []},
        {"schema": "batho.other.v1", "residuals": []},
        [1, 2, 3],
    ]
    for case in cases:
        _write_residuals(tmp_path, json.dumps(case))
        result = read_residuals(tmp_path)
        assert result["present"] is True, case
        assert result["schema"] == "invalid", case
        assert result["residuals"] == [], case
        assert result["warnings"], case


def test_oversized_file_rejected_with_warning(tmp_path: Path) -> None:
    document = _valid_document()
    text = json.dumps(document)
    padded = text + (" " * (MAX_RESIDUALS_BYTES + 1 - len(text)))
    _write_residuals(tmp_path, padded)
    before = _snapshot(tmp_path)
    result = read_residuals(tmp_path)
    assert result["present"] is True
    assert result["schema"] == "invalid"
    assert result["residuals"] == []
    assert result["warnings"]
    assert any(
        "1 MiB" in warning or "exceeds" in warning for warning in result["warnings"]
    )
    assert _snapshot(tmp_path) == before


def test_directory_at_residuals_path_returns_invalid(tmp_path: Path) -> None:
    path = residuals_path(tmp_path)
    path.mkdir(parents=True)
    result = read_residuals(tmp_path)
    assert result["present"] is True
    assert result["schema"] == "invalid"
    assert result["warnings"]


def test_reader_never_writes_for_legacy_or_invalid(tmp_path: Path) -> None:
    for content in (
        json.dumps([_valid_entry()]),
        "{broken",
        json.dumps(_valid_document()),
    ):
        _write_residuals(tmp_path, content)
        before = _snapshot(tmp_path)
        read_residuals(tmp_path)
        assert _snapshot(tmp_path) == before


def test_validate_valid_document_returns_no_errors_and_does_not_mutate() -> None:
    document = _valid_document(
        residuals=[
            _valid_entry(),
            _valid_entry(kind="not-split-worthy", ref="42", ownership="ManualReview"),
        ],
        extra_top_level="allowed",
    )
    original = copy.deepcopy(document)
    assert validate_residuals_document(document) == []
    assert document == original


def test_validate_rejects_non_object_documents() -> None:
    for document in (None, [], [_valid_entry()], "doc", 3):
        errors = validate_residuals_document(document)
        assert errors


def test_validate_error_cases_cover_schema_and_top_level_fields() -> None:
    assert validate_residuals_document({})
    assert validate_residuals_document(_valid_document(schema="wrong"))
    assert validate_residuals_document(_valid_document(schema=123))
    document = _valid_document()
    del document["updated_at"]
    assert any("updated_at" in error for error in validate_residuals_document(document))
    document = _valid_document()
    del document["session"]
    assert any("session" in error for error in validate_residuals_document(document))
    document = _valid_document()
    del document["residuals"]
    assert any("residuals" in error for error in validate_residuals_document(document))
    assert validate_residuals_document(_valid_document(residuals="nope"))
    assert validate_residuals_document(_valid_document(residuals=["nope"]))


def test_validate_error_cases_cover_entry_fields_and_enums() -> None:
    for field in ("kind", "ref", "reason", "ownership", "session"):
        document = _valid_document()
        del document["residuals"][0][field]
        errors = validate_residuals_document(document)
        assert any(field in error for error in errors), field
        document = _valid_document()
        document["residuals"][0][field] = 123
        errors = validate_residuals_document(document)
        assert any(field in error for error in errors), field
    assert validate_residuals_document(
        _valid_document(residuals=[_valid_entry(kind="bogus")])
    )
    assert validate_residuals_document(
        _valid_document(residuals=[_valid_entry(ownership="Bogus")])
    )
    assert validate_residuals_document(
        _valid_document(residuals=[_valid_entry(reason="")])
    )
    assert validate_residuals_document(
        _valid_document(residuals=[_valid_entry(session="")])
    )
