"""ARCH-ORCH-011: append_journal_entries owns schema/applied_at stamps —
caller-supplied values must not override them."""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import JOURNAL_SCHEMA, journal_path
from batho.modules.agent_layer.journal import (
    append_journal_entries,
    read_journal,
)


def test_arch_orch_011_caller_stamps_cannot_override(tmp_path: Path) -> None:
    forged_stamp = "1999-01-01T00:00:00+00:00"
    entry = {
        "op": "label",
        "payload": {},
        "member_digest": "d" * 16,
        "member_ids": ["a"],
        "source_file": "decisions.json",
        "run_uuid": None,
        "schema": "batho.foreign.v9",
        "applied_at": forged_stamp,
    }

    written = append_journal_entries(tmp_path, [entry])
    assert written == 1

    raw = json.loads(journal_path(tmp_path).read_text(encoding="utf-8").splitlines()[0])
    assert raw["schema"] == JOURNAL_SCHEMA
    assert raw["applied_at"] != forged_stamp
    assert raw["op"] == "label"
    assert raw["member_ids"] == ["a"]

    # Caller's dict is left untouched.
    assert entry["schema"] == "batho.foreign.v9"
    assert entry["applied_at"] == forged_stamp

    # Because the stamp wins, the entry is admitted by the reader.
    entries = read_journal(tmp_path)
    assert len(entries) == 1
    assert entries[0]["schema"] == JOURNAL_SCHEMA
