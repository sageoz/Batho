"""ARCH-ORCH-010: gc/load/export hygiene — timestamp-prune normalization,
single gc sweep path, no dynamic __import__, atomic output writes, no dead
streaming surface."""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]


def test_arch_orch_010_prune_runs_normalizes_timestamps(tmp_path: Path, monkeypatch) -> None:
    from batho.orchestrator import gc as gc_mod

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)

    class FakeDB:
        def __init__(self):
            self.deleted: list[str] = []

        def list_runs(self):
            return [
                # Newer than threshold (2026-12-20T05:00:00Z), naive with space
                {"run_uuid": "new_naive", "started_at": "2026-12-20 17:00:00"},
                # 2026-12-20T07:00+05:00 == 02:00Z -> older than threshold
                {"run_uuid": "old_offset", "started_at": "2026-12-20T07:00:00+05:00"},
                # Clearly old
                {"run_uuid": "old_utc", "started_at": "2026-12-19T00:00:00+00:00"},
            ]

        def delete_run(self, run_uuid):
            self.deleted.append(run_uuid)

    monkeypatch.setattr(gc_mod, "datetime", FakeDatetime)
    db = FakeDB()
    result = gc_mod._run_gc_command(
        gc_mod.GCOptions(root=tmp_path, command="runs", older_than=1),
        db,
        tmp_path,
    )
    assert result["success"]
    assert set(db.deleted) == {"old_offset", "old_utc"}


def test_arch_orch_010_gc_vacuum_and_orphans_share_one_code_path() -> None:
    source = (_REPO / "batho" / "orchestrator" / "gc.py").read_text(encoding="utf-8")
    assert source.count("db.garbage_collect()") == 1


def test_arch_orch_010_export_uses_module_level_re() -> None:
    source = (_REPO / "batho" / "orchestrator" / "export.py").read_text(encoding="utf-8")
    assert '__import__("re")' not in source
    assert "import re\n" in source


def test_arch_orch_010_export_write_output_is_atomic(tmp_path: Path, monkeypatch) -> None:
    from batho.orchestrator import export as export_mod

    out = tmp_path / "out.json"
    out.write_text("old", encoding="utf-8")

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError):
        export_mod._write_output("new", out)
    assert out.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob("*.tmp*")) == []
    assert list(tmp_path.glob(".*.tmp*")) == []


def test_arch_orch_010_load_meta_write_is_atomic(tmp_path: Path, monkeypatch) -> None:
    from batho.orchestrator import load as load_mod

    current = tmp_path / "current"
    current.mkdir()
    meta = current / "meta.json"
    meta.write_text(json.dumps({"old": True}), encoding="utf-8")

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError):
        load_mod._write_bsg_meta(current, {})
    assert json.loads(meta.read_text(encoding="utf-8")) == {"old": True}
    assert list(current.glob("*.tmp*")) == []
    assert list(current.glob(".*.tmp*")) == []


def test_arch_orch_010_export_result_has_no_dead_streaming_field() -> None:
    from batho.orchestrator import export as export_mod

    field_names = {f.name for f in dataclasses.fields(export_mod.ExportResult)}
    assert "stream_generator" not in field_names
    source = Path(export_mod.__file__).read_text(encoding="utf-8")
    assert "stream_generator" not in source
    assert "optional streaming" not in source
