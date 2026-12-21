"""ARCH-STOR-002: run metrics use the Arrow entities table, no dead SQLite probe."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa
from structlog.testing import capture_logs

from batho.modules.storage.arrow_store import metrics as metrics_mod
from batho.modules.storage.arrow_store.compaction import write_ipc
from batho.modules.storage.arrow_store.metrics import compute_run_metrics
from batho.modules.storage.arrow_store.schemas import (
    ENTITIES_SCHEMA,
    RELATIONSHIPS_SCHEMA,
)


def _write_metrics_tables(root: Path) -> None:
    entities = pa.table(
        {
            "entity_key": pa.array([1, 2], type=pa.int64()),
            "run_id": pa.array([1, 1], type=pa.int32()),
            "entity_name": pa.array(
                ["alpha", "beta"], type=pa.dictionary(pa.int32(), pa.utf8())
            ),
            "entity_type": pa.array(
                ["FUNCTION", "CLASS"], type=pa.dictionary(pa.int16(), pa.utf8())
            ),
            "fqn": pa.array(["pkg.alpha", "pkg.beta"], type=pa.large_utf8()),
            "file_path": pa.array(
                ["src/a.py", "src/b.py"],
                type=pa.dictionary(pa.int32(), pa.utf8()),
            ),
            "line_number": pa.array([1, 2], type=pa.int32()),
            "signature": pa.array([None, None], type=pa.large_utf8()),
            "is_exported": pa.array([True, False], type=pa.bool_()),
        },
        schema=ENTITIES_SCHEMA,
    )
    relationships = pa.table(
        {
            "source_key": pa.array([1, 1], type=pa.int64()),
            "target_key": pa.array([2, 2], type=pa.int64()),
            "relation_type": pa.array(
                ["CALLS", "CALLS"], type=pa.dictionary(pa.int16(), pa.utf8())
            ),
            "run_id": pa.array([1, 1], type=pa.int32()),
            "metadata_json": pa.array(["{}", "{}"], type=pa.utf8()),
        },
        schema=RELATIONSHIPS_SCHEMA,
    )
    write_ipc(entities, root / "entities.ipc")
    write_ipc(relationships, root / "relationships.ipc")


class _Store:
    def __init__(self, root: Path) -> None:
        self.entities_path = root / "entities.ipc"
        self.relationships_path = root / "relationships.ipc"
        self.run_internal_id = 1


class _NoConnectionDb:
    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"compute_run_metrics touched db.{name}")


def test_arch_stor_002_metrics_never_probe_db_connection(tmp_path: Path) -> None:
    _write_metrics_tables(tmp_path)

    with capture_logs() as logs:
        result = compute_run_metrics(_Store(tmp_path), _NoConnectionDb(), tmp_path)

    assert result["context_overview"]["total_entities"] == 2
    assert result["context_overview"]["total_relationships"] == 2
    assert result["context_overview"]["total_files"] == 2
    assert result["context_overview"]["entity_types"] == {"FUNCTION": 1, "CLASS": 1}
    assert result["artifact_payload"]["rel_count_per_file"] == {"src/a.py": 2}
    assert result["structural_metrics"]["top_coupled_files"] == [
        {"file_path": "src/a.py", "coupling": 2},
        {"file_path": "src/b.py", "coupling": 2},
    ]
    assert not logs


def test_arch_stor_002_metrics_source_has_no_dead_probe_or_dir_sentinel() -> None:
    source = Path(metrics_mod.__file__).read_text(encoding="utf-8")

    assert "db.connection" not in source
    assert "string_dict" not in source
    assert '"key_to_fp" in dir()' not in source
    assert "key_to_fp" in source


def test_arch_stor_002_rel_count_per_file_populated_without_db(tmp_path: Path) -> None:
    _write_metrics_tables(tmp_path)

    result = compute_run_metrics(_Store(tmp_path), object(), tmp_path)

    assert result["artifact_payload"]["rel_count_per_file"] == {"src/a.py": 2}
    assert result["structural_metrics"]["top_coupled_files"]
