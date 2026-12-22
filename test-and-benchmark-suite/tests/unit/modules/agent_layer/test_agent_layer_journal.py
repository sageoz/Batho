"""Unit tests for the append-only refinement journal (spec-03 Phase C).

Covers malformed-line tolerance, schema filtering, append ordering, and
the append-only invariant — the journal is the replay machinery's only
input, so a torn write must never poison replay.
"""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import JOURNAL_SCHEMA, journal_path
from batho.modules.agent_layer.journal import (
    append_journal_entries,
    read_journal,
    read_journal_file,
)


def _entry(op: str, members: list[str]) -> dict:
    return {
        "op": op,
        "payload": {},
        "member_digest": "d" * 16,
        "member_ids": sorted(members),
        "source_file": "decisions.json",
        "run_uuid": None,
    }


def test_read_missing_file_returns_empty(tmp_path: Path):
    assert read_journal_file(tmp_path / "nope.jsonl") == []
    assert read_journal(tmp_path) == []


def test_torn_last_line_skipped_prior_entries_read(tmp_path: Path):
    """A truncated/torn final line (crashed append) must be skipped without
    poisoning the entries that preceded it."""
    path = tmp_path / "journal.jsonl"
    good = {"schema": JOURNAL_SCHEMA, "op": "merge", "member_ids": ["a"]}
    path.write_text(
        json.dumps(good) + "\n" + '{"schema": "batho.agent_jo', encoding="utf-8"
    )
    entries = read_journal_file(path)
    assert len(entries) == 1
    assert entries[0]["op"] == "merge"


def test_blank_and_foreign_schema_lines_skipped_independently(tmp_path: Path):
    path = tmp_path / "journal.jsonl"
    mine = {"schema": JOURNAL_SCHEMA, "op": "label", "member_ids": ["a"]}
    foreign = {"schema": "batho.something_else.v1", "op": "merge"}
    path.write_text(
        "\n"
        + json.dumps(foreign)
        + "\n"
        + "   \n"
        + json.dumps(mine)
        + "\n"
        + "not json at all\n",
        encoding="utf-8",
    )
    entries = read_journal_file(path)
    assert entries == [mine]


def test_append_then_read_roundtrip_preserves_order(tmp_path: Path):
    entries = [
        _entry("merge", ["a", "b"]),
        _entry("label", ["c"]),
        _entry("split", ["d", "e"]),
    ]
    written = append_journal_entries(tmp_path, entries)
    assert written == 3
    back = read_journal(tmp_path)
    assert [e["op"] for e in back] == ["merge", "label", "split"]
    # stamped at append time
    assert all(e["schema"] == JOURNAL_SCHEMA for e in back)
    assert all(e.get("applied_at") for e in back)


def test_append_empty_writes_nothing(tmp_path: Path):
    assert append_journal_entries(tmp_path, []) == 0
    assert not journal_path(tmp_path).exists()


def test_entries_never_pruned_across_repeated_appends(tmp_path: Path):
    """Append-only invariant: repeated appends accumulate — no entry is
    ever auto-removed, even across many generations of refinement."""
    total = 0
    for i in range(5):
        total += append_journal_entries(tmp_path, [_entry("label", [f"e{i}"])])
    assert total == 5
    back = read_journal(tmp_path)
    assert len(back) == 5
    assert [e["member_ids"] for e in back] == [[f"e{i}"] for i in range(5)]
