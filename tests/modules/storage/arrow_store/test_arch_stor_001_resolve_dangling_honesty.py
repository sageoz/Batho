"""ARCH-STOR-001 regression: dangling repair honesty without dead SQLite path."""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_store import BsgScratchStore
from batho.modules.storage.arrow_store.compaction import read_ipc


def test_arch_stor_001_dead_sqlite_path_removed():
    import batho.modules.storage.arrow_store.store as store_module

    assert not hasattr(store_module, "_stub_target_matches")
    assert not hasattr(store_module.BsgScratchStore, "_patch_rel_blobs")

    source = Path(store_module.__file__).read_text(encoding="utf-8")
    assert "db.connection" not in source
    assert "db.transaction" not in source
    assert "SELECT bsg_rel_view FROM file_artifacts" not in source


def test_arch_stor_001_resolve_dangling_reports_unsupported_view_sync_honestly(
    tmp_path: Path, monkeypatch
):
    import batho.modules.storage.arrow_store.store as store_module

    events: list[tuple[str, str, dict]] = []

    class _RecordingLogger:
        def debug(self, event: str, **kwargs):
            events.append(("debug", event, kwargs))

        def info(self, event: str, **kwargs):
            events.append(("info", event, kwargs))

        def warning(self, event: str, **kwargs):
            events.append(("warning", event, kwargs))

        def error(self, event: str, **kwargs):
            events.append(("error", event, kwargs))

    monkeypatch.setattr(store_module, "LOGGER", _RecordingLogger())

    batho_dir = tmp_path / ".batho"
    store = BsgScratchStore(
        run_uuid="arch-stor-001", batho_dir=batho_dir, run_internal_id=1
    )
    keys = store.bulk_get_or_create_entity_keys(["eid:src", "eid:tgt"])
    store.append_entities(
        [
            (
                keys["eid:src"],
                1,
                "SrcFunc",
                "FUNCTION",
                None,
                "src/a.py",
                1,
                None,
                False,
            ),
            (
                keys["eid:tgt"],
                1,
                "TgtClass",
                "CLASS",
                None,
                "src/b.py",
                5,
                None,
                False,
            ),
        ]
    )
    store.append_dangling([(keys["eid:src"], "TgtClass", "IMPORTS", 1)])
    store.compact()

    resolved = store.resolve_dangling(db=object())

    assert resolved == 1
    names = [event for _level, event, _kwargs in events]
    assert "failed_to_patch_rel_blob" not in names
    assert names.count("dangling_rels_view_update_unsupported") == 1
    assert "dangling_resolved" in names
    assert len(read_ipc(store.dangling_path)) == 0
