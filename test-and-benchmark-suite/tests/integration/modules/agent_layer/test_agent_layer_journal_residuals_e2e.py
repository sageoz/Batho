"""Filesystem integration coverage for agent-layer journal and residuals."""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import JOURNAL_SCHEMA, agent_dir, journal_path
from batho.modules.agent_layer.journal import (
    append_journal_entries,
    read_journal,
    read_journal_file,
)
from batho.modules.agent_layer.residuals import (
    MAX_RESIDUALS_BYTES,
    RESIDUALS_SCHEMA,
    read_residuals,
    residuals_path,
    validate_residuals_document,
)


def _entry(op: str, member: str, label: str = "core") -> dict:
    return {
        "op": op,
        "payload": {"label": label},
        "member_digest": "abc123",
        "member_ids": [member],
        "source_file": "decisions.json",
    }


def test_journal_append_read_malformed_and_stamps(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    assert read_journal(root) == []
    assert read_journal_file(journal_path(root)) == []
    assert append_journal_entries(root, []) == 0

    written = append_journal_entries(
        root,
        [
            _entry("label", "e1"),
            {
                **_entry("merge", "e2"),
                "schema": "bogus.v0",
                "applied_at": "2020-01-01T00:00:00+00:00",
            },
        ],
    )
    assert written == 2
    path = journal_path(root)
    assert path == agent_dir(root) / "journal.jsonl"
    assert path.is_file()

    with path.open("a", encoding="utf-8") as fh:
        fh.write("not-json\n")
        fh.write("[1, 2]\n")
        fh.write(json.dumps({"schema": "other.schema", "op": "label"}) + "\n")
        fh.write(
            json.dumps({**_entry("split", "e3"), "schema": JOURNAL_SCHEMA}) + "\n"
        )

    entries = read_journal(root)
    assert len(entries) == 3
    assert [e["op"] for e in entries] == ["label", "merge", "split"]
    assert all(e["schema"] == JOURNAL_SCHEMA for e in entries)
    assert entries[0]["applied_at"] != "2020-01-01T00:00:00+00:00"


def test_residuals_reader_valid_legacy_malformed_and_caps(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    path = residuals_path(root)
    assert path == agent_dir(root) / "residuals.json"

    missing = read_residuals(root)
    assert missing == {
        "present": False,
        "schema": None,
        "residuals": [],
        "warnings": [],
    }

    entry = {
        "kind": "gap",
        "ref": "GAP-COV-1",
        "reason": "not coverable",
        "ownership": "ManualReview",
        "session": "s1",
    }
    document = {
        "schema": RESIDUALS_SCHEMA,
        "updated_at": "2026-01-01T00:00:00Z",
        "session": "s1",
        "residuals": [entry],
    }
    assert validate_residuals_document(document) == []
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    valid = read_residuals(root)
    assert valid["present"] is True
    assert valid["schema"] == RESIDUALS_SCHEMA
    assert valid["residuals"] == [entry]
    assert valid["warnings"] == []

    path.write_text(json.dumps([entry]), encoding="utf-8")
    legacy_list = read_residuals(root)
    assert legacy_list["schema"] == "legacy"
    assert legacy_list["residuals"] == [entry]
    assert any("top-level list" in w for w in legacy_list["warnings"])

    path.write_text(json.dumps({"residuals": [entry]}), encoding="utf-8")
    unversioned = read_residuals(root)
    assert unversioned["schema"] == "legacy"
    assert any("missing schema" in w for w in unversioned["warnings"])

    path.write_text("{broken", encoding="utf-8")
    malformed = read_residuals(root)
    assert malformed["schema"] == "invalid"
    assert malformed["residuals"] == []
    assert any("malformed" in w for w in malformed["warnings"])

    path.write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
    assert read_residuals(root)["schema"] == "invalid"

    path.write_text("x" * (MAX_RESIDUALS_BYTES + 1), encoding="utf-8")
    oversized = read_residuals(root)
    assert oversized["schema"] == "invalid"
    assert any("exceeds 1 MiB cap" in w for w in oversized["warnings"])
