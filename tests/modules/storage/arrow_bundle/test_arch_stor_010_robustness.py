"""ARCH-STOR-010: storage robustness cluster regressions.

Covers:
  - atomic unpack staging (failed unpack leaves no final IPC payloads)
  - manifest shape validation raises RuntimeError (not AttributeError)
  - reader corruption vs missing-table distinction
  - fsync durability on manifest and IPC writes
  - logged recoverable degradation (no silent except pass)
  - structlog consistency in incremental.py
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest
import zstandard as zstd
from structlog.testing import capture_logs

from batho.modules.storage.arrow_bundle.manager import BathoBundleManager
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.modules.storage.arrow_bundle.schemas import BUNDLE_SCHEMA_VERSION, RUNS_SCHEMA
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc


def _manifest(*, active_files: Any = None, generation: int = 1) -> dict[str, Any]:
    return {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": generation,
        "active_files": {} if active_files is None else active_files,
        "last_run_uuid": "r1",
    }


def test_arch_stor_010_unpack_stages_payloads_atomically(tmp_path: Path) -> None:
    cctx = zstd.ZstdCompressor(level=3)
    zip_path = tmp_path / "broken.batho"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(_manifest()))
        zf.writestr("alpha.ipc.zst", cctx.compress(b"alpha-ipc-bytes"))
        zf.writestr("beta.ipc.zst", b"not-a-zstd-payload")

    artifact_dir = tmp_path / "artifact"
    mgr = BathoBundleManager(artifact_dir)
    with pytest.raises(RuntimeError):
        mgr.unpack_artifact(zip_path)

    assert not list(artifact_dir.glob("*.ipc"))
    assert not list(artifact_dir.glob("*.tmp"))
    assert not (artifact_dir / "meta.json").exists()


@pytest.mark.parametrize(
    "bad_manifest",
    [
        {"schema_version": BUNDLE_SCHEMA_VERSION, "generation": 1, "active_files": []},
        [],
        {"schema_version": BUNDLE_SCHEMA_VERSION, "generation": 1, "active_files": {"runs": 7}},
    ],
)
def test_arch_stor_010_unpack_rejects_malformed_manifest_shape(
    tmp_path: Path, bad_manifest: Any
) -> None:
    cctx = zstd.ZstdCompressor(level=3)
    zip_path = tmp_path / "malformed.batho"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(bad_manifest))
        zf.writestr("runs.ipc.zst", cctx.compress(b"runs-payload"))

    mgr = BathoBundleManager(tmp_path / "artifact")
    with pytest.raises(RuntimeError):
        mgr.unpack_artifact(zip_path)


def test_arch_stor_010_reader_distinguishes_corrupt_from_missing(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir()
    (artifact_dir / "runs.v1.ipc").write_bytes(b"truncated-ipc-payload")
    (artifact_dir / "meta.json").write_text(
        json.dumps(_manifest(active_files={"runs": "runs.v1.ipc"})),
        encoding="utf-8",
    )

    from batho.modules.storage.arrow_bundle.reader import BundleReadError

    reader = BathoBundleReader(artifact_dir)
    table = reader.read_table("runs")
    assert table.num_rows == 0
    assert reader.table_error("runs") is not None
    assert reader.last_error("runs") is not None
    assert reader.table_exists("runs") is True

    with pytest.raises(BundleReadError):
        reader.read_table("runs", raise_on_error=True)

    # Missing tables stay empty without an error.
    assert reader.read_table("agent_views").num_rows == 0
    assert reader.table_error("agent_views") is None
    assert reader.table_exists("agent_views") is False


def test_arch_stor_010_manifest_write_fsyncs_file_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, str]] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        import stat

        mode = os.fstat(fd).st_mode
        events.append(("fsync", "dir" if stat.S_ISDIR(mode) else "file"))
        real_fsync(fd)

    def spy_replace(src: Any, dst: Any) -> None:
        events.append(("replace", str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    mgr = BathoBundleManager(tmp_path / "artifact")
    mgr.create_layout()
    mgr._write_manifest_atomic(_manifest())

    file_sync = events.index(("fsync", "file"))
    replace_idx = events.index(("replace", str(mgr.manifest_path)))
    dir_sync = events.index(("fsync", "dir"))
    assert file_sync < replace_idx < dir_sync


def test_arch_stor_010_ipc_writes_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    from batho.modules.storage.arrow_store.compaction import write_ipc
    from batho.modules.storage.arrow_store.schemas import ENTITIES_SCHEMA
    import pyarrow as pa

    simple_path = tmp_path / "simple.ipc"
    write_simple_ipc(
        [
            {
                "run_uuid": "r1",
                "schema_version": BUNDLE_SCHEMA_VERSION,
                "started_at": "2024-01-01T00:00:00Z",
                "completed_at": None,
                "status": "running",
                "git_commit": None,
                "git_branch": None,
                "root_path": "/repo",
                "entity_count": 0,
                "rel_count": 0,
                "file_count": 0,
                "duration_ms": None,
                "error_message": None,
            }
        ],
        RUNS_SCHEMA,
        simple_path,
    )
    assert len(fsync_calls) >= 1
    fsync_calls.clear()

    table = pa.table(
        {
            "entity_key": pa.array([], type=pa.int64()),
            "run_id": pa.array([], type=pa.int32()),
            "entity_name": pa.array([], type=pa.dictionary(pa.int32(), pa.utf8())),
            "entity_type": pa.array([], type=pa.dictionary(pa.int16(), pa.utf8())),
            "fqn": pa.array([], type=pa.large_utf8()),
            "file_path": pa.array([], type=pa.dictionary(pa.int32(), pa.utf8())),
            "line_number": pa.array([], type=pa.int32()),
            "signature": pa.array([], type=pa.large_utf8()),
            "is_exported": pa.array([], type=pa.bool_()),
        },
        schema=ENTITIES_SCHEMA,
    )
    write_ipc(table, tmp_path / "entities.ipc")
    assert len(fsync_calls) >= 1


def test_arch_stor_010_corrupt_stream_load_is_logged(tmp_path: Path) -> None:
    from batho.modules.storage.arrow_store.store import BsgScratchStore

    store = BsgScratchStore(
        run_uuid="arch-stor-010-log",
        batho_dir=tmp_path,
        run_internal_id=1,
    )
    corrupt = store._stream_dir / "entities_stream.ipc.zst"
    corrupt.write_bytes(b"corrupt-stream")

    with capture_logs() as logs:
        rows = store._load_stream_rows_entities(corrupt)

    assert rows == []
    assert any(entry.get("event") == "stream_rows_load_failed" for entry in logs)


def test_arch_stor_010_metrics_does_not_probe_db_connection(tmp_path: Path) -> None:
    from batho.modules.storage.arrow_store.metrics import compute_run_metrics

    class _Store:
        entities_path = tmp_path / "missing_entities.ipc"
        relationships_path = tmp_path / "missing_relationships.ipc"
        run_internal_id = 1

    class _Db:
        def connection(self, read_only: bool = True):
            raise AssertionError("dead SQLite probe touched")

    with capture_logs() as logs:
        metrics = compute_run_metrics(_Store(), _Db(), tmp_path)

    assert metrics["context_overview"]["total_entities"] == 0
    assert not any(entry.get("event") == "metrics_file_paths_failed" for entry in logs)


def test_arch_stor_010_no_silent_except_pass_in_storage_unit() -> None:
    storage_root = Path(__file__).resolve().parents[4] / "batho" / "modules" / "storage"
    violations: list[str] = []
    for path in sorted(storage_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            body = [
                stmt
                for stmt in node.body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            if len(body) == 1 and isinstance(body[0], ast.Pass):
                violations.append(f"{path.relative_to(storage_root)}:{node.lineno}")
    assert not violations, f"silent except-pass sites remain: {violations}"


def test_arch_stor_010_incremental_uses_module_logger() -> None:
    from batho.modules.storage.arrow_bundle import incremental

    source = inspect.getsource(incremental)
    assert "import structlog" not in source
    assert "get_logger(__name__, component=" in source

    with capture_logs() as logs:
        incremental.LOGGER.debug("incremental_probe", count=1)
    assert logs and logs[0].get("component") == "incremental"
