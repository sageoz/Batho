"""ARCH-INTEG-001 regression: audit log persisted once with a valid hash chain."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import batho.modules.integrity.engine as engine_module
from batho.modules.integrity.engine import FixContext


class _FakeLogger:
    def __init__(self) -> None:
        self.info_events: list[tuple[str, dict]] = []
        self.warning_events: list[tuple[str, dict]] = []

    def info(self, event: str, **kwargs):
        self.info_events.append((event, kwargs))

    def warning(self, event: str, **kwargs):
        self.warning_events.append((event, kwargs))

    def error(self, event: str, **kwargs):
        self.info_events.append((event, kwargs))


def test_arch_integ_001_audit_persisted_once_with_valid_hash_chain(
    tmp_path: Path, monkeypatch
):
    fake = _FakeLogger()
    monkeypatch.setattr(engine_module, "LOGGER", fake)

    ctx = FixContext(root=tmp_path, db=MagicMock())
    ctx.log_audit("check_completed", {"check_name": "bundle"})
    ctx.log_audit("repair_completed", {"success": True})
    ctx.persist_audit_log()

    audit_events = [
        kwargs
        for event, kwargs in fake.info_events
        if event == "audit_log_entry"
    ]
    assert len(audit_events) == 2
    assert [entry["action"] for entry in audit_events] == [
        "check_completed",
        "repair_completed",
    ]
    assert ctx.audit_log == []

    path = tmp_path / ".batho" / "audit.jsonl"
    assert path.exists()
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 2
    entries = [json.loads(line) for line in lines]
    assert [entry["action"] for entry in entries] == [
        "check_completed",
        "repair_completed",
    ]

    previous_hash = hashlib.sha256(b"genesis").hexdigest()
    for entry in entries:
        assert entry["run_id"] == ctx.run_id
        assert entry["previous_hash"] == previous_hash
        payload = {key: value for key, value in entry.items() if key != "hash"}
        expected_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest()
        assert entry["hash"] == expected_hash
        previous_hash = entry["hash"]

    ctx.persist_audit_log()
    assert [
        kwargs
        for event, kwargs in fake.info_events
        if event == "audit_log_entry"
    ] == audit_events
    assert (
        len(
            [
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        )
        == 2
    )


def test_arch_integ_001_audit_without_path_reports_unpersisted(monkeypatch):
    fake = _FakeLogger()
    monkeypatch.setattr(engine_module, "LOGGER", fake)

    ctx = FixContext(root=None, db=MagicMock())
    ctx.log_audit("check_completed", {})
    ctx.persist_audit_log()

    assert any(
        event == "audit_log_unpersisted"
        for event, _kwargs in fake.warning_events
    )
    assert len(
        [
            kwargs
            for event, kwargs in fake.info_events
            if event == "audit_log_entry"
        ]
    ) == 1
