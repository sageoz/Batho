"""batho/modules/agent_layer/journal — append-only refinement journal.

Every successful ``communities apply`` records one entry per decision here.
Entries carry the full membership snapshot of their target — not just a
digest — because replay matching needs overlap ratios for the optional
fuzzy path, and digests alone can't measure overlap. The journal is the
replay machinery's only input; it is append-only by design (entries whose
structure dies are reported dead but never auto-removed — structure may
oscillate, and pruning is a manual decision).

Entry shape (``batho.agent_journal.v1``)::

    {
      "schema": "batho.agent_journal.v1",
      "op": "label" | "merge" | "split",
      "payload": {...},              # op-specific: label name/confidence,
                                     # merge evidence, split sub_groups...
      "member_digest": "…16hex",     # compute_member_digest(member_ids)
      "member_ids": [...],           # full snapshot — fuzzy + verification
      "applied_at": "ISO-8601",
      "source_file": "name of the decisions file applied",
      "run_uuid": "artifact run at apply time" | null
    }
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from batho.modules.agent_layer import JOURNAL_SCHEMA, journal_path
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="agent_journal")


def read_journal_file(path: Path) -> list[dict[str, Any]]:
    """Entries from one journal file in append order. Malformed lines are
    skipped — a partial write must never poison replay."""
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    skipped_malformed = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            skipped_malformed += 1
            continue
        if not isinstance(entry, dict):
            skipped_malformed += 1
            continue
        if entry.get("schema") == JOURNAL_SCHEMA:
            entries.append(entry)
    if skipped_malformed:
        LOGGER.debug(
            "journal_malformed_lines_skipped",
            path=path.as_posix(),
            skipped=skipped_malformed,
        )
    return entries


def read_journal(root: Path | str) -> list[dict[str, Any]]:
    """All journal entries in append order; empty when no journal exists."""
    return read_journal_file(journal_path(root))


def append_journal_entries(
    root: Path | str,
    entries: list[dict[str, Any]],
) -> int:
    """Append entries to the journal. Returns count written. Each entry is
    stamped with schema/applied_at here — callers supply op/payload/
    member_digest/member_ids/source_file (+optional run_uuid)."""
    if not entries:
        return 0
    path = journal_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    lines = []
    for entry in entries:
        overridden = [key for key in ("schema", "applied_at") if key in entry]
        if overridden:
            LOGGER.warning(
                "journal_entry_stamps_overridden",
                keys=overridden,
            )
        record = {**entry, "schema": JOURNAL_SCHEMA, "applied_at": stamp}
        lines.append(json.dumps(record, sort_keys=True, default=str))
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(lines)
