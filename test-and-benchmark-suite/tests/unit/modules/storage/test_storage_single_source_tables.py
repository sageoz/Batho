"""ARCH-STOR-008: single-sourced row->table builders and pseudo-target prefixes."""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_store import store as store_mod
from batho.modules.storage.arrow_store.schemas import (
    DANGLING_SCHEMA,
    ENTITIES_SCHEMA,
    RELATIONSHIPS_SCHEMA,
)
from batho.modules.storage.arrow_store.store import BsgScratchStore


def test_store_has_no_duplicate_row_builders() -> None:
    assert not hasattr(store_mod, "_rows_to_entities_table")
    assert not hasattr(store_mod, "_rows_to_relationships_table")
    assert not hasattr(store_mod, "_rows_to_dangling_table")
    assert not hasattr(store_mod, "PSEUDO_TARGET_PREFIXES")


def test_pseudo_prefixes_single_definition_site() -> None:
    from batho.modules.storage.arrow_bundle import helpers

    assert hasattr(helpers, "PSEUDO_TARGET_PREFIXES")


def test_compaction_exposes_rows_to_table_builders() -> None:
    from batho.modules.storage.arrow_store import compaction

    assert callable(getattr(compaction, "rows_to_entities_table", None))
    assert callable(getattr(compaction, "rows_to_relationships_table", None))
    assert callable(getattr(compaction, "rows_to_dangling_table", None))


def test_stream_and_compacted_output_byte_identical(
    tmp_path: Path,
) -> None:
    from batho.modules.storage.arrow_store.compaction import (
        compact_dangling,
        compact_entities,
        compact_relationships,
        rows_to_dangling_table,
        rows_to_entities_table,
        rows_to_relationships_table,
        write_ipc,
    )

    entity_rows = [
        (1, 1, "Alpha", "FUNCTION", "pkg.Alpha", "src/a.py", 3, "def Alpha()", True),
        (2, 1, "Beta", "CLASS", "pkg.Beta", "src/b.py", 7, None, False),
    ]
    rel_rows = [(1, 2, "IMPORTS", 1, "{}")]
    dangling_rows = [(1, "Beta", "CALLS", 1)]

    pairs = [
        (
            rows_to_entities_table,
            ENTITIES_SCHEMA,
            compact_entities,
            entity_rows,
        ),
        (
            rows_to_relationships_table,
            RELATIONSHIPS_SCHEMA,
            compact_relationships,
            rel_rows,
        ),
        (
            rows_to_dangling_table,
            DANGLING_SCHEMA,
            compact_dangling,
            dangling_rows,
        ),
    ]
    for idx, (builder, schema, compactor, rows) in enumerate(pairs):
        direct = tmp_path / f"direct_{idx}.ipc"
        compacted = tmp_path / f"compact_{idx}.ipc"
        table = builder(rows)
        assert table.schema == schema
        write_ipc(table, direct)
        compactor(rows, compacted)
        assert direct.read_bytes() == compacted.read_bytes()

        direct_empty = tmp_path / f"direct_empty_{idx}.ipc"
        compacted_empty = tmp_path / f"compact_empty_{idx}.ipc"
        write_ipc(builder([]), direct_empty)
        compactor([], compacted_empty)
        assert direct_empty.read_bytes() == compacted_empty.read_bytes()


def test_store_stream_spill_uses_schema_columns(tmp_path: Path) -> None:
    from batho.modules.storage.arrow_store.compaction import (
        _read_stream_zst,
        read_ipc,
    )

    store = BsgScratchStore(
        run_uuid="arch-stor-008",
        batho_dir=tmp_path,
        run_internal_id=1,
    )
    keys = store.bulk_get_or_create_entity_keys(["eid:a", "eid:b"])
    store.append_entities(
        [
            (
                keys["eid:a"],
                1,
                "Alpha",
                "FUNCTION",
                "pkg.Alpha",
                "src/a.py",
                3,
                None,
                False,
            ),
            (keys["eid:b"], 1, "Beta", "CLASS", "pkg.Beta", "src/b.py", 7, None, True),
        ]
    )
    store.append_relationships([(keys["eid:a"], keys["eid:b"], "IMPORTS", 1, "{}")])
    store.append_dangling([(keys["eid:a"], "Beta", "CALLS", 1)])

    store._flush_entities()
    store._flush_relationships()
    store._flush_dangling()

    assert (
        _read_stream_zst(store._stream_dir / "entities_stream.ipc.zst").schema
        == ENTITIES_SCHEMA
    )
    assert (
        _read_stream_zst(store._stream_dir / "relationships_stream.ipc.zst").schema
        == RELATIONSHIPS_SCHEMA
    )
    assert (
        _read_stream_zst(store._stream_dir / "dangling_stream.ipc.zst").schema
        == DANGLING_SCHEMA
    )

    store.compact()
    assert read_ipc(store.entities_path).schema == ENTITIES_SCHEMA
    assert read_ipc(store.relationships_path).schema == RELATIONSHIPS_SCHEMA
    assert read_ipc(store.dangling_path).schema == DANGLING_SCHEMA
