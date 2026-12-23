"""BathoBundle — Arrow Bundle façade replacing BathoDatabase.

Public API mirrors BathoDatabase exactly so callers in build.py, patch.py,
export.py, gc.py, history.py, fix.py, and unified_cache.py need only update
their import paths and the constructor call.

Storage layout:
  <repo_root>/.batho/artifact/   — working copy (plain IPC files)
  <repo_root>/.batho/bsg/        — BSG graph index (Arrow, unchanged)
"""

from __future__ import annotations

import hashlib
import re
import threading
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from batho.utils.logging import get_logger

from .helpers import (
    accumulate_scratch_rows,
)
from .manager import BathoBundleManager
from .paths import batho_lock_path, resolve_bundle_dir
from .reader import BathoBundleReader
from .schemas import (
    BUNDLE_SCHEMA_VERSION,
    FILE_CHANGELOG_SCHEMA,
    FILE_TRACKING_SCHEMA,
    RUN_ARTIFACTS_SCHEMA,
    RUNS_SCHEMA,
)
from .writer import BathoBundleWriter, read_ipc_table, write_simple_ipc

LOGGER = get_logger(__name__, component="arrow_bundle")

# Post-GC tmp sweep: minimum age before a stray *.tmp.ipc is considered
# abandoned — closes the window where another process has opened writer
# streams but not yet committed its "running" run row.
_TMP_SWEEP_MIN_AGE_S: float = 300.0

_BUNDLE_CACHE: weakref.WeakValueDictionary[str, "BathoBundle"] = (
    weakref.WeakValueDictionary()
)
_BUNDLE_CACHE_LOCK = threading.RLock()


def artifact_dirname(root: Path) -> str:
    dirname = root.resolve().name
    sanitized = re.sub(r"[^a-z0-9_-]", "-", dirname.lower())
    sanitized = re.sub(r"-+", "-", sanitized).strip("-")
    if not sanitized or sanitized == "default":
        path_hash = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:8]
        sanitized = f"default-{path_hash}"
    return sanitized


def get_bundle(repo_root: Path | str) -> "BathoBundle":
    """Get or create a cached BathoBundle for a repository (replaces get_database)."""
    root = Path(repo_root).resolve()
    key = str(root)
    with _BUNDLE_CACHE_LOCK:
        existing = _BUNDLE_CACHE.get(key)
        if existing is not None and not existing._closed:
            return existing
        bundle = BathoBundle(root)
        _BUNDLE_CACHE[key] = bundle
        return bundle


class BathoBundle:
    """Arrow Bundle storage engine — drop-in replacement for BathoDatabase.

    Persists all Batho artifact data as plain Arrow IPC files in
    .batho/artifact/ with generation-MVCC for concurrent safety.
    """

    def __init__(self, repo_root: Path | str) -> None:
        self._repo_root = Path(repo_root).resolve()
        self._artifact_dir = resolve_bundle_dir(self._repo_root)
        self._manager = BathoBundleManager(
            self._artifact_dir,
            lock_path=batho_lock_path(self._repo_root),
        )
        self._reader = BathoBundleReader(
            self._artifact_dir,
            manager=self._manager,
        )
        self._lock = threading.RLock()
        self._closed = False

        self._run_rows: list[dict[str, Any]] = []
        self._file_tracking_rows: list[dict[str, Any]] = []
        self._changelog_rows: list[dict[str, Any]] = []
        self._run_artifact_rows: list[dict[str, Any]] = []
        self._run_uuid_by_internal_id: dict[int, str] = {}

        self._next_file_id: int = self._compute_next_file_id()
        self._file_id_cache: dict[str, int] = {}
        self._existing_id_to_path: dict[int, str] = {}
        self._load_file_id_cache_into_fields()

        self._writers: dict[int, BathoBundleWriter] = {}
        # Non-stub EXTERNAL_SYMBOL ids already persisted under a real file in
        # each run — lets the __external_symbols__ write skip them instead of
        # duplicating the entity_id in agent_views.
        self._externals_written: dict[int, set[str]] = {}
        self._current_run_internal_id: int = 0

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    @property
    def artifact_dir(self) -> Path:
        return self._artifact_dir

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_layout(self) -> Path:
        """Create the artifact layout before a mutating write."""
        return self._manager.create_layout()

    def _compute_next_file_id(self) -> int:
        p = self._active_or_empty("file_tracking")
        if p is None:
            return 1
        table = read_ipc_table(p)
        if table.num_rows == 0 or "file_id" not in table.schema.names:
            return 1
        import pyarrow.compute as pc

        max_id = pc.max(table.column("file_id")).as_py()
        if max_id is None:
            return 1
        return int(max_id) + 1

    def _load_file_id_cache_into_fields(self) -> None:
        """Populate _file_id_cache and _existing_id_to_path from file_tracking table."""
        p = self._active_or_empty("file_tracking")
        if p is None:
            return
        table = read_ipc_table(p)
        if table.num_rows == 0 or "file_path" not in table.schema.names:
            return
        paths = table.column("file_path").to_pylist()
        ids = table.column("file_id").to_pylist()
        for path, fid in zip(paths, ids):
            self._file_id_cache[path] = fid
            self._existing_id_to_path[fid] = path

    def _active_or_empty(self, name: str) -> Path | None:
        return self._manager.active_path(name)

    def _get_or_create_file_id(self, file_path: str) -> int:
        file_path = str(file_path).replace("\\", "/")
        with self._lock:
            if file_path in self._file_id_cache:
                return self._file_id_cache[file_path]
            fid = self._next_file_id
            while fid in self._existing_id_to_path:
                fid = self._next_file_id
                self._next_file_id += 1
            self._next_file_id = fid + 1
            self._file_id_cache[file_path] = fid
            self._existing_id_to_path[fid] = file_path
            return fid

    def _flush_runs(self, run_uuid: str) -> None:
        if not self._run_rows:
            return
        existing_table = read_ipc_table(self._active_or_empty("runs"))
        if existing_table.num_rows > 0:
            existing_rows = existing_table.to_pylist()
            merged = {r["run_uuid"]: r for r in existing_rows}
            for r in self._run_rows:
                merged[r["run_uuid"]] = r
            all_rows = list(merged.values())
        else:
            all_rows = list(self._run_rows)

        self._ensure_layout()
        tmp = self._artifact_dir / "runs.tmp.ipc"
        write_simple_ipc(all_rows, RUNS_SCHEMA, tmp)
        self._manager.commit_patch({"runs": tmp}, run_uuid)
        self._run_rows = []
        self._reader.invalidate("runs")

    def _flush_file_tracking(self, run_uuid: str) -> None:
        existing_table = read_ipc_table(self._active_or_empty("file_tracking"))
        existing_rows = (
            existing_table.to_pylist() if existing_table.num_rows > 0 else []
        )
        merged: dict[str, dict] = {r["file_path"]: r for r in existing_rows}

        # Apply explicit tracking rows first
        for r in self._file_tracking_rows:
            merged[r["file_path"]] = r

        # Auto-seed minimal entries for any file_id assigned but not yet tracked
        now = datetime.now(timezone.utc).isoformat()
        for file_path, file_id in self._file_id_cache.items():
            if file_path not in merged:
                merged[file_path] = {
                    "file_id": file_id,
                    "file_path": file_path,
                    "content_hash": "",
                    "mtime_ns": None,
                    "inode": None,
                    "size": 0,
                    "is_indexed": True,
                    "last_run_uuid": run_uuid,
                    "updated_at": now,
                    "encoding": None,
                }

        if not merged:
            return

        all_rows = list(merged.values())
        self._ensure_layout()
        tmp = self._artifact_dir / "file_tracking.tmp.ipc"
        write_simple_ipc(all_rows, FILE_TRACKING_SCHEMA, tmp)
        self._manager.commit_patch({"file_tracking": tmp}, run_uuid)
        self._file_tracking_rows = []
        self._reader.invalidate("file_tracking")

    def _flush_changelog(self, run_uuid: str) -> None:
        if not self._changelog_rows:
            return
        existing_table = read_ipc_table(self._active_or_empty("file_changelog"))
        all_rows = (
            existing_table.to_pylist() if existing_table.num_rows > 0 else []
        ) + self._changelog_rows
        self._ensure_layout()
        tmp = self._artifact_dir / "file_changelog.tmp.ipc"
        write_simple_ipc(all_rows, FILE_CHANGELOG_SCHEMA, tmp)
        self._manager.commit_patch({"file_changelog": tmp}, run_uuid)
        self._changelog_rows = []
        self._reader.invalidate("file_changelog")

    def _flush_run_artifacts(self, run_uuid: str) -> None:
        if not self._run_artifact_rows:
            return
        existing_table = read_ipc_table(self._active_or_empty("run_artifacts"))
        if existing_table.num_rows > 0:
            existing_rows = existing_table.to_pylist()
            merged = {r["run_uuid"]: r for r in existing_rows}
            for r in self._run_artifact_rows:
                merged[r["run_uuid"]] = r
            all_rows = list(merged.values())
        else:
            all_rows = list(self._run_artifact_rows)
        self._ensure_layout()
        tmp = self._artifact_dir / "run_artifacts.tmp.ipc"
        write_simple_ipc(all_rows, RUN_ARTIFACTS_SCHEMA, tmp)
        self._manager.commit_patch({"run_artifacts": tmp}, run_uuid)
        self._run_artifact_rows = []
        self._reader.invalidate("run_artifacts")

    # ------------------------------------------------------------------
    # Index Runs
    # ------------------------------------------------------------------

    def create_run(
        self,
        run_uuid: str,
        *,
        schema_version: str = "",
        root_path: str = "",
        git_commit: str | None = None,
        git_branch: str | None = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        row = {
            "run_uuid": run_uuid,
            "schema_version": schema_version or BUNDLE_SCHEMA_VERSION,
            "started_at": now,
            "completed_at": None,
            "status": "running",
            "git_commit": git_commit,
            "git_branch": git_branch,
            "root_path": root_path or str(self._repo_root),
            "entity_count": 0,
            "rel_count": 0,
            "file_count": 0,
            "duration_ms": None,
            "error_message": None,
        }
        with self._lock:
            self._run_rows.append(row)
            persisted_count = len(self._reader.get_all_runs())
            internal_id = persisted_count + len(self._run_rows)
            self._run_uuid_by_internal_id[internal_id] = run_uuid
            self._current_run_internal_id = internal_id
            self._writers[internal_id] = BathoBundleWriter(
                self._artifact_dir, internal_id
            )
            self._flush_runs(run_uuid)
        return internal_id

    def get_run_internal_id(self, run_uuid: str) -> int | None:
        return self._reader.get_run_internal_id(run_uuid)

    def _active_view_counts(self) -> tuple[int, int, int] | None:
        """Count active view rows for run accounting.

        Entities reconcile on unique ``entity_id`` (precompiled extraction may
        preserve duplicate-named entity rows); relationships and files use
        raw view row counts (``rels_views`` / ``file_tracking``).
        """
        try:
            agent_table = self._reader._get_table("agent_views")
            raw_entities = int(agent_table.num_rows)
            if raw_entities and "entity_id" in agent_table.schema.names:
                entity_count = int(
                    pc.count_distinct(agent_table.column("entity_id")).as_py() or 0
                )
            else:
                entity_count = raw_entities
            rel_count = int(self._reader._get_table("rels_views").num_rows)
            file_count = int(self._reader._get_table("file_tracking").num_rows)
            return entity_count, rel_count, file_count
        except Exception as exc:
            LOGGER.warning("active_view_counts_failed", error=str(exc))
            return None

    def complete_run(
        self,
        run_uuid: str,
        *,
        entity_count: int = 0,
        rel_count: int = 0,
        file_count: int = 0,
        duration_ms: int | None = None,
        is_patch: bool = False,
        counts_from_views: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            found = False
            for row in self._run_rows:
                if row["run_uuid"] == run_uuid:
                    row["status"] = "completed"
                    row["completed_at"] = now
                    row["entity_count"] = entity_count
                    row["rel_count"] = rel_count
                    row["file_count"] = file_count
                    row["duration_ms"] = duration_ms
                    found = True
                    break
            if not found:
                existing_table = read_ipc_table(self._active_or_empty("runs"))
                if existing_table.num_rows > 0:
                    existing_rows = existing_table.to_pylist()
                    for row in existing_rows:
                        if row["run_uuid"] == run_uuid:
                            row["status"] = "completed"
                            row["completed_at"] = now
                            row["entity_count"] = entity_count
                            row["rel_count"] = rel_count
                            row["file_count"] = file_count
                            row["duration_ms"] = duration_ms
                            self._run_rows.append(row)
                            break

            run_internal_id = None
            for k, v in self._run_uuid_by_internal_id.items():
                if v == run_uuid:
                    run_internal_id = k
                    break
            if run_internal_id is None:
                run_internal_id = self.get_run_internal_id(run_uuid)

            streams: dict[str, Path] = {}
            if run_internal_id is not None and run_internal_id in self._writers:
                writer = self._writers.pop(run_internal_id)
                try:
                    streams = writer.finalize()
                except BaseException:
                    writer.abort()
                    raise
            if run_internal_id is not None:
                self._externals_written.pop(run_internal_id, None)

            self._flush_file_tracking(run_uuid)

            if is_patch and streams:
                streams = self._merge_patch_views(run_uuid, streams)

            if streams:
                self._manager.commit_patch(streams, run_uuid)
                for name in streams:
                    self._reader.invalidate(name)

            if counts_from_views:
                active_counts = self._active_view_counts()
                if active_counts is not None:
                    view_entities, view_rels, view_files = active_counts
                    for row in self._run_rows:
                        if row.get("run_uuid") == run_uuid:
                            row["entity_count"] = view_entities
                            row["rel_count"] = view_rels
                            row["file_count"] = view_files
                            break

            self._flush_runs(run_uuid)
            self._flush_changelog(run_uuid)
            self._flush_run_artifacts(run_uuid)

    def fail_run(self, run_uuid: str, *, error_message: str = "") -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            found = False
            for row in self._run_rows:
                if row["run_uuid"] == run_uuid:
                    row["status"] = "failed"
                    row["completed_at"] = now
                    row["error_message"] = error_message
                    found = True
                    break
            if not found:
                existing_table = read_ipc_table(self._active_or_empty("runs"))
                if existing_table.num_rows > 0:
                    existing_rows = existing_table.to_pylist()
                    for row in existing_rows:
                        if row["run_uuid"] == run_uuid:
                            row["status"] = "failed"
                            row["completed_at"] = now
                            row["error_message"] = error_message
                            self._run_rows.append(row)
                            break
            run_internal_id = None
            for k, v in self._run_uuid_by_internal_id.items():
                if v == run_uuid:
                    run_internal_id = k
                    break
            if run_internal_id is None:
                run_internal_id = self.get_run_internal_id(run_uuid)

            if run_internal_id is not None:
                writer = self._writers.pop(run_internal_id, None)
                if writer is not None:
                    writer.abort()
                self._externals_written.pop(run_internal_id, None)
            self._flush_file_tracking(run_uuid)
            self._flush_runs(run_uuid)

    def get_latest_run_id(self) -> str | None:
        return self._reader.get_latest_run_id()

    def get_run(self, run_uuid: str) -> dict[str, Any] | None:
        return self._reader.get_run(run_uuid)

    def list_runs(self) -> list[dict[str, Any]]:
        return self._reader.get_all_runs()

    def read_table(
        self, logical_name: str, *, raise_on_error: bool = False
    ) -> pa.Table:
        return self._reader.read_table(logical_name, raise_on_error=raise_on_error)

    def table_error(self, logical_name: str) -> str | None:
        return self._reader.table_error(logical_name)

    def last_error(self, logical_name: str) -> str | None:
        return self._reader.last_error(logical_name)

    def table_exists(self, logical_name: str) -> bool:
        return self._reader.table_exists(logical_name)

    def active_table_path(self, logical_name: str) -> Path | None:
        return self._manager.active_path(logical_name)

    def invalidate_reader(self, logical_name: str | None = None) -> None:
        self._reader.invalidate(logical_name)

    def writer_for(self, run_internal_id: int) -> BathoBundleWriter:
        with self._lock:
            writer = self._writers.get(run_internal_id)
            if writer is None:
                writer = BathoBundleWriter(self._artifact_dir, run_internal_id)
                self._writers[run_internal_id] = writer
            return writer

    def delete_run(self, run_uuid: str) -> None:
        with self._lock:
            table = read_ipc_table(self._active_or_empty("runs"))
            if table.num_rows == 0:
                return
            import pyarrow.compute as pc

            mask = pc.invert(pc.equal(table.column("run_uuid"), run_uuid))
            filtered = table.filter(mask)
            self._ensure_layout()
            tmp = self._artifact_dir / "runs.tmp.ipc"
            with ipc.new_file(str(tmp), RUNS_SCHEMA) as w:
                for batch in filtered.to_batches():
                    w.write_batch(batch)
            self._manager.commit_patch({"runs": tmp}, run_uuid)
            self._reader.invalidate("runs")

    def get_entity_count(self, run_uuid: str) -> int:
        run = self.get_run(run_uuid)
        return run["entity_count"] if run else 0

    def get_relationship_count(self, run_uuid: str) -> int:
        run = self.get_run(run_uuid)
        return run["rel_count"] if run else 0

    # ------------------------------------------------------------------
    # Patch view merge helpers
    # ------------------------------------------------------------------

    def _write_ipc_table(self, table: pa.Table, path: Path) -> None:
        """Write a pyarrow Table to an IPC file, creating parent dirs if needed."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with ipc.new_file(str(path), table.schema) as writer:
            writer.write_table(table)

    def _build_entity_id_remap(
        self,
        base_path: Path,
        new_path: Path,
        replaced_file_ids: set[int],
    ) -> dict[str, str]:
        """Return old entity_id -> new entity_id for changed files.

        Match is by (name, entity_type, start_line) within the replaced file set.
        """
        remap: dict[str, str] = {}
        base_table = read_ipc_table(base_path)
        if base_table.num_rows == 0 or not base_table.column_names:
            return remap
        new_table = read_ipc_table(new_path)
        if new_table.num_rows == 0 or not new_table.column_names:
            return remap

        base_filter = pc.is_in(base_table["file_id"], pa.array(list(replaced_file_ids)))
        base_changed = base_table.filter(base_filter)
        new_filter = pc.is_in(new_table["file_id"], pa.array(list(replaced_file_ids)))
        new_changed = new_table.filter(new_filter)

        new_by_key: dict[tuple[str, str, int], str] = {}
        for row in new_changed.to_pylist():
            key = (
                row.get("name", ""),
                row.get("entity_type", ""),
                int(row.get("start_line", 0)),
            )
            new_by_key[key] = row.get("entity_id", "")

        for row in base_changed.to_pylist():
            key = (
                row.get("name", ""),
                row.get("entity_type", ""),
                int(row.get("start_line", 0)),
            )
            old_id = row.get("entity_id", "")
            new_id = new_by_key.get(key)
            if new_id and old_id and new_id != old_id:
                remap[old_id] = new_id
        return remap

    def _merge_view_table(
        self,
        logical_name: str,
        base_path: Path,
        new_path: Path,
        run_uuid: str,
        valid_file_ids: set[int],
        replaced_file_ids: set[int],
        entity_id_remap: dict[str, str] | None = None,
    ) -> Path:
        """Merge a base view table with a patch run table.

        Drops base rows for files that were changed or deleted and appends the
        new rows. For rels_views, remaps target_id values for entities that
        were re-issued IDs during the patch.
        """
        new_table = read_ipc_table(new_path)
        base_table = read_ipc_table(base_path)

        if new_table.num_rows == 0 and not new_table.column_names:
            if base_table.num_rows == 0 or not base_table.column_names:
                return new_path
            keep = pc.and_(
                pc.is_in(base_table["file_id"], pa.array(list(valid_file_ids))),
                pc.invert(
                    pc.is_in(base_table["file_id"], pa.array(list(replaced_file_ids)))
                ),
            )
            merged = base_table.filter(keep)
        elif base_table.num_rows == 0 or not base_table.column_names:
            merged = new_table
        else:
            keep = pc.and_(
                pc.is_in(base_table["file_id"], pa.array(list(valid_file_ids))),
                pc.invert(
                    pc.is_in(base_table["file_id"], pa.array(list(replaced_file_ids)))
                ),
            )
            base_kept = base_table.filter(keep)
            # Backfill missing columns on base_kept so schemas match for concat.
            # This handles patching old artifacts that predate schema additions
            # (e.g. roles/confidence columns added in T04/T05).
            new_schema = new_table.schema
            for field in new_schema:
                if field.name not in base_kept.schema.names:
                    base_kept = base_kept.append_column(
                        field.name,
                        pa.nulls(base_kept.num_rows, type=field.type),
                    )
            # Also handle extra columns on base_kept that new_table lacks (drop them)
            for col_name in list(base_kept.schema.names):
                if col_name not in new_schema.names:
                    base_kept = base_kept.drop(col_name)
            # Reorder base_kept columns to match new_table's schema exactly.
            # pa.concat_tables requires identical schemas including column order.
            ordered_cols = [base_kept.column(f.name) for f in new_schema]
            base_kept = pa.Table.from_arrays(ordered_cols, schema=new_schema)
            merged = pa.concat_tables([base_kept, new_table])

        if logical_name == "rels_views" and entity_id_remap and merged.num_rows > 0:
            columns = merged.to_pydict()
            columns["target_id"] = [
                entity_id_remap.get(t, t) for t in columns["target_id"]
            ]
            merged = pa.Table.from_pydict(columns, schema=merged.schema)

        if merged.num_rows > 0:
            sort_idx = pc.sort_indices(merged, sort_keys=[("file_id", "ascending")])
            merged = merged.take(sort_idx)

        out = self._artifact_dir / f"{logical_name}.merged.{run_uuid}.tmp.ipc"
        self._write_ipc_table(merged, out)
        LOGGER.info(
            "view_table_merged",
            logical_name=logical_name,
            merged_rows=merged.num_rows,
            base_rows=base_table.num_rows,
            new_rows=new_table.num_rows,
            output=str(out),
        )
        return out

    def _merge_patch_views(
        self,
        run_uuid: str,
        streams: dict[str, Path],
    ) -> dict[str, Path]:
        """Return merged view paths for a patch run.

        Reads the previous active generation, merges it with the per-run
        view tables produced by the patch, and remaps dangling target IDs.
        """
        merged: dict[str, Path] = dict(streams)
        LOGGER.info(
            "patch_view_merge_started", run_uuid=run_uuid, streams=list(streams.keys())
        )

        tracking = self._reader.get_all_file_tracking()
        valid_file_ids = {info["file_id"] for info in tracking.values()}
        replaced_file_ids = {
            info["file_id"]
            for info in tracking.values()
            if info.get("last_run_uuid") == run_uuid
        }

        base_agent_path = self._manager.active_path("agent_views")
        base_storage_path = self._manager.active_path("storage_views")
        base_rels_path = self._manager.active_path("rels_views")

        entity_id_remap: dict[str, str] = {}
        if (
            "agent_views" in streams
            and base_agent_path is not None
            and base_agent_path.exists()
        ):
            entity_id_remap = self._build_entity_id_remap(
                base_agent_path,
                streams["agent_views"],
                replaced_file_ids,
            )

        for logical_name, base_path in [
            ("agent_views", base_agent_path),
            ("storage_views", base_storage_path),
            ("rels_views", base_rels_path),
        ]:
            new_path = streams.get(logical_name)
            if new_path is None:
                if base_path is not None and base_path.exists():
                    dummy = (
                        self._artifact_dir / f"{logical_name}.empty.{run_uuid}.tmp.ipc"
                    )
                    merged[logical_name] = self._merge_view_table(
                        logical_name,
                        base_path,
                        dummy,
                        run_uuid,
                        valid_file_ids,
                        replaced_file_ids,
                        entity_id_remap if logical_name == "rels_views" else None,
                    )
                continue

            if base_path is None or not base_path.exists():
                continue

            out = self._merge_view_table(
                logical_name,
                base_path,
                new_path,
                run_uuid,
                valid_file_ids,
                replaced_file_ids,
                entity_id_remap if logical_name == "rels_views" else None,
            )
            merged[logical_name] = out
            # The run-scoped writer tmp is fully consumed by the merge — the
            # merged output is what commit_patch stamps into .vN. Dropping the
            # input here avoids leaking <name>.tmp.ipc debris per patch.
            if out != new_path:
                try:
                    new_path.unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.debug(
                        "patch_tmp_cleanup_failed",
                        path=str(new_path),
                        error=str(exc),
                    )

        LOGGER.info(
            "patch_view_merge_complete",
            run_uuid=run_uuid,
            merged_views=list(merged.keys()),
            valid_files=len(valid_file_ids),
            replaced_files=len(replaced_file_ids),
            remapped_entities=len(entity_id_remap),
        )
        return merged

    # ------------------------------------------------------------------
    # File Artifacts
    # ------------------------------------------------------------------

    def insert_file_artifacts_batch(
        self,
        run_internal_id: int,
        batch_items: list[dict[str, Any]],
        store: Any = None,
        delta_store: Any = None,
        entity_ids_global: set[str] | None = None,
    ) -> None:
        if not batch_items:
            return

        if entity_ids_global is not None:
            entity_ids_in_batch: set[str] = entity_ids_global
        else:
            entity_ids_in_batch = set()
            for item in batch_items:
                avd = item.get("agent_view_data") or {}
                for e in avd.get("entities", []):
                    eid = e.get("id")
                    if eid:
                        entity_ids_in_batch.add(eid)

        with self._lock:
            writer = self._writers.get(run_internal_id)
            if writer is None:
                writer = BathoBundleWriter(self._artifact_dir, run_internal_id)
                self._writers[run_internal_id] = writer

            for item in batch_items:
                file_path = item["file_path"]
                content_hash = item.get("content_hash", "")
                agent_view = item.get("agent_view_data") or {}
                storage_view = item.get("storage_delta_data") or {}
                rels = item.get("relationships_data") or []
                file_id = self._get_or_create_file_id(file_path)

                if file_path == "__external_symbols__":
                    # The synthetic file is the catalog of externals that are
                    # not already persisted under a referencing file — skip
                    # covered ids or the entity_id appears twice in agent_views.
                    covered = self._externals_written.get(run_internal_id)
                    if covered:
                        agent_view = {
                            **agent_view,
                            "entities": [
                                e
                                for e in agent_view.get("entities", [])
                                if e.get("id") not in covered
                            ],
                        }
                elif file_path not in ("", "."):
                    covered = self._externals_written.setdefault(run_internal_id, set())
                    for _e in agent_view.get("entities", []):
                        _eid = str(_e.get("id") or "")
                        if (
                            (_e.get("entity_type") or _e.get("type"))
                            == "EXTERNAL_SYMBOL"
                            and _eid
                            and not _eid.startswith("unresolved:")
                        ):
                            covered.add(_eid)

                writer.write_file_artifact(
                    file_id=file_id,
                    agent=agent_view,
                    storage=storage_view,
                    rels=rels,
                    content_hash=content_hash,
                )

                if store is not None:
                    accumulate_scratch_rows(
                        store=store,
                        run_internal_id=run_internal_id,
                        file_path=file_path,
                        agent_view_data=agent_view,
                        relationships_data=rels,
                        entity_ids_in_batch=entity_ids_in_batch,
                        delta_store=delta_store,
                    )

    def append_relationships_for_file(
        self,
        run_internal_id: int,
        file_path: str,
        rels: list[dict[str, Any]],
    ) -> None:
        """Append additional relationships for a file to the bundle.

        Used to add synthesized CONTAINS relationships (from Rust impl blocks
        and Go receivers) that weren't in the original per-file extraction rels.
        Does NOT reset existing rels — appends only.

        Args:
            run_internal_id: The run's internal ID.
            file_path: Repo-relative file path.
            rels: List of relationship dicts to append.
        """
        if not rels:
            return
        with self._lock:
            writer = self._writers.get(run_internal_id)
            if writer is None:
                return
            file_id = self._get_or_create_file_id(file_path)
            writer.write_rels_only(file_id, rels)

    def set_stub_resolutions(
        self,
        run_internal_id: int,
        mapping: dict[str, tuple[str, float, dict[str, Any]]],
        entity_meta: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Attach stub-resolution rewrites to the run's open writer.

        The graph builder resolves contextual stubs in memory after the
        per-file rels blobs were already streamed here. The mapping
        (stub_id -> (resolved_target_id, confidence, metadata_merge)) is
        applied to the run's rels table when the writer finalizes, so the
        persisted view matches the resolved in-memory graph (and the BSG
        payloads, which already snapshot the post-resolution graph).

        ``entity_meta`` (stub_id -> metadata merge dict) additionally persists
        stub_resolution_state / resolved_target_id / resolution_strategy /
        resolution_confidence onto the stub entity rows in agent_views.
        """
        if not mapping and not entity_meta:
            return
        with self._lock:
            writer = self._writers.get(run_internal_id)
            if writer is not None:
                writer.set_stub_rewrites(mapping, entity_meta)

    def get_file_artifacts(
        self,
        run_internal_id: int,
        include_storage: bool = False,
        include_relationships: bool = True,
    ) -> list[dict[str, Any]]:
        """Retrieve all file artifacts for a run as expanded dicts.

        file_tracking is generation-scoped, not run-scoped: this always reads
        the active generation. Warn loudly when the caller asked for a
        superseded run so `export --run` doesn't silently serve stale-vs-active
        mismatches.
        """
        requested_uuid = self._resolve_run_uuid(run_internal_id)
        latest_uuid = self._reader.get_latest_run_id()
        if requested_uuid and latest_uuid and requested_uuid != latest_uuid:
            LOGGER.warning(
                "file_artifacts_non_active_run",
                requested_run=requested_uuid,
                serving_run=latest_uuid,
                hint="file_tracking is generation-scoped; artifacts are the active generation",
            )
        tracking_table = read_ipc_table(self._active_or_empty("file_tracking"))
        if tracking_table.num_rows == 0:
            return []

        tracking_rows = tracking_table.to_pylist()

        results = []
        for tr in tracking_rows:
            file_id = tr["file_id"]
            file_path = tr["file_path"]
            content_hash = tr.get("content_hash", "")

            artifacts = self._reader.get_file_artifacts_by_id(
                file_id, include_storage=include_storage
            )
            agent_rows = artifacts.get("agent_view", [])
            rels_rows = artifacts.get("rels_view", []) if include_relationships else []
            storage_by_id: dict[str, dict] = {}
            if include_storage:
                storage_rows = artifacts.get("storage_view", [])
                storage_by_id = {r.get("entity_id"): r for r in storage_rows}

            entities: list[dict] = []
            for row in agent_rows:
                ent: dict[str, Any] = {
                    "id": row.get("entity_id"),
                    "name": row.get("name"),
                    "type": row.get("entity_type"),
                    "entity_type": row.get("entity_type"),
                    "start_line": row.get("start_line"),
                    "end_line": row.get("end_line"),
                    "signature": row.get("signature"),
                    "content_hash": row.get("content_hash"),
                    "is_exported": row.get("is_exported", False),
                    "fqn": row.get("fqn"),
                }
                ent_meta_json = row.get("metadata_json")
                if ent_meta_json:
                    try:
                        import json as _json

                        ent["metadata"] = _json.loads(ent_meta_json)
                    except (TypeError, ValueError) as exc:
                        LOGGER.debug(
                            "entity_metadata_decode_failed",
                            file_path=file_path,
                            entity_id=row.get("entity_id"),
                            error=str(exc),
                        )
                if include_storage:
                    sr = storage_by_id.get(ent["id"])
                    if sr:
                        ent["raw_content"] = sr.get("raw_content")
                        ent["raw_bytes"] = sr.get("raw_bytes")
                        ent["leading_whitespace"] = sr.get("leading_ws")
                        ent["trailing_whitespace"] = sr.get("trailing_ws")
                        ent["ast_node_type"] = sr.get("ast_node_type")
                        ent["parent_id"] = sr.get("parent_id")
                        ent["start_byte"] = sr.get("start_byte")
                        ent["end_byte"] = sr.get("end_byte")
                        ent["syntax_glue"] = {
                            "leading_whitespace": sr.get("leading_ws") or "",
                            "trailing_whitespace": sr.get("trailing_ws") or "",
                        }
                entities.append(ent)

            rels_expanded: list[dict] = []
            for rr in rels_rows:
                rel: dict[str, Any] = {
                    "source_id": rr.get("source_id"),
                    "target_id": rr.get("target_id"),
                    "type": rr.get("relation_type"),
                    "relationship_type": rr.get("relation_type"),
                    "roles": rr.get("roles"),
                    "confidence": rr.get("confidence"),
                }
                meta_json = rr.get("metadata_json")
                if meta_json:
                    try:
                        import json as _json

                        rel["metadata"] = _json.loads(meta_json)
                    except (TypeError, ValueError) as exc:
                        LOGGER.debug(
                            "relation_metadata_decode_failed",
                            file_path=file_path,
                            error=str(exc),
                        )
                rels_expanded.append(rel)

            results.append(
                {
                    "file_path": file_path,
                    "content_hash": content_hash,
                    "graph": {
                        "entities": entities,
                        "relationships": rels_expanded,
                    },
                }
            )

        return results

    def get_agent_entities_for_file(
        self,
        run_internal_id: int,
        file_path: str,
    ) -> list[dict[str, Any]]:
        file_path = str(file_path).replace("\\", "/")
        file_id = self._file_id_cache.get(file_path)
        if file_id is None:
            file_id = self._reader.file_id_for_path(file_path)
        if file_id is None:
            return []

        agent_rows = self._reader._slice_for_file("agent_views", file_id)
        return [
            {
                "id": r.get("entity_id"),
                "name": r.get("name"),
                "type": r.get("entity_type"),
                "entity_type": r.get("entity_type"),
                "start_line": r.get("start_line"),
                "end_line": r.get("end_line"),
                "signature": r.get("signature"),
                "is_exported": r.get("is_exported", False),
                "fqn": r.get("fqn"),
                "content_hash": r.get("content_hash"),
            }
            for r in agent_rows
        ]

    # ------------------------------------------------------------------
    # File Tracking
    # ------------------------------------------------------------------

    def upsert_file_tracking(self, records: list[dict[str, Any]]) -> int:
        if not records:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            for r in records:
                file_path = str(r["file_path"]).replace("\\", "/")
                file_id = self._get_or_create_file_id(file_path)
                mtime_ns = r.get("mtime_ns")
                if mtime_ns is None:
                    mtime = r.get("mtime")
                    if mtime is not None:
                        try:
                            mtime_ns = int(float(mtime) * 1e9)
                        except (TypeError, ValueError) as exc:
                            LOGGER.debug(
                                "tracking_mtime_parse_failed",
                                file_path=file_path,
                                error=str(exc),
                            )
                            mtime_ns = None
                self._file_tracking_rows.append(
                    {
                        "file_id": file_id,
                        "file_path": file_path,
                        "content_hash": r.get("content_hash", ""),
                        "mtime_ns": mtime_ns,
                        "inode": r.get("inode"),
                        "size": int(r.get("size", 0)),
                        "is_indexed": bool(r.get("is_indexed", False)),
                        "last_run_uuid": r.get("last_run_id"),
                        "updated_at": now,
                        "encoding": r.get("encoding", "utf-8"),
                    }
                )
            if not self._writers:
                self._flush_file_tracking(self._cache_flush_run_uuid())
        return len(records)

    def flush_file_tracking(self) -> None:
        """Persist any buffered file-tracking rows (no-op when empty)."""
        with self._lock:
            if not self._file_tracking_rows:
                return
            self._flush_file_tracking(self._cache_flush_run_uuid())

    def _cache_flush_run_uuid(self) -> str:
        latest = self._reader.get_latest_run_id()
        return latest if latest else "cache_flush"

    def get_file_tracking(self, file_path: str) -> dict[str, Any] | None:
        return self._reader.get_file_tracking(str(file_path).replace("\\", "/"))

    def get_all_file_tracking(self) -> dict[str, dict[str, Any]]:
        return self._reader.get_all_file_tracking()

    def get_all_file_hashes(self) -> dict[str, str]:
        return self._reader.get_all_file_hashes()

    def get_unindexed_files_with_details(self) -> list[dict[str, Any]]:
        return self._reader.get_unindexed_files_with_details()

    def delete_file_tracking(self, file_path: str) -> None:
        file_path = str(file_path).replace("\\", "/")
        with self._lock:
            table = read_ipc_table(self._active_or_empty("file_tracking"))
            if table.num_rows == 0:
                return
            import pyarrow.compute as pc

            mask = pc.invert(pc.equal(table.column("file_path"), file_path))
            filtered = table.filter(mask)
            self._ensure_layout()
            tmp = self._artifact_dir / "file_tracking.tmp.ipc"
            with ipc.new_file(str(tmp), FILE_TRACKING_SCHEMA) as w:
                for batch in filtered.to_batches():
                    w.write_batch(batch)
            self._manager.commit_patch({"file_tracking": tmp}, "delete_tracking")
            self._file_id_cache.pop(file_path, None)
            self._reader.invalidate("file_tracking")

    def delete_file_tracking_batch(self, file_paths: list[str]) -> int:
        if not file_paths:
            return 0
        posix_paths = [str(fp).replace("\\", "/") for fp in file_paths]
        path_set = set(posix_paths)
        with self._lock:
            table = read_ipc_table(self._active_or_empty("file_tracking"))
            if table.num_rows == 0:
                return 0
            import pyarrow.compute as pc

            existing = table.column("file_path").to_pylist()
            mask = pa.array([p not in path_set for p in existing])
            filtered = table.filter(mask)
            removed = table.num_rows - filtered.num_rows
            self._ensure_layout()
            tmp = self._artifact_dir / "file_tracking.tmp.ipc"
            with ipc.new_file(str(tmp), FILE_TRACKING_SCHEMA) as w:
                for batch in filtered.to_batches():
                    w.write_batch(batch)
            self._manager.commit_patch({"file_tracking": tmp}, "delete_tracking_batch")
            for fp in file_paths:
                self._file_id_cache.pop(fp, None)
            self._reader.invalidate("file_tracking")
            return removed

    # ------------------------------------------------------------------
    # File Changelog
    # ------------------------------------------------------------------

    def _resolve_run_uuid(self, rid: Any) -> str:
        if not rid:
            return ""
        if isinstance(rid, str):
            return rid
        # It's an int. Check in-memory mapping first.
        with self._lock:
            if rid in self._run_uuid_by_internal_id:
                return self._run_uuid_by_internal_id[rid]
        # Fallback to position-based indexing across persisted + in-flight runs
        # (Needed for backwards compatibility and test mocks that bypass create_run)
        persisted_runs = self._reader.get_all_runs()
        all_runs = persisted_runs + self._run_rows
        if 0 < rid <= len(all_runs):
            return all_runs[rid - 1].get("run_uuid", "")
        return ""

    def record_file_changelog(
        self,
        run_id: int | str,
        base_run_id: int | str | None,
        diffs: list[Any],
    ) -> None:
        if not diffs:
            return

        run_uuid = self._resolve_run_uuid(run_id)
        base_run_uuid = self._resolve_run_uuid(base_run_id)

        now = datetime.now(timezone.utc).isoformat()

        def _gv(obj: Any, key: str, default: Any = "") -> Any:
            if isinstance(obj, dict):
                return obj.get(key, default)
            return getattr(obj, key, default)

        def _normalize_changed_fields(val: Any) -> list[str]:
            if val is None:
                return []
            if isinstance(val, list):
                return [str(v) for v in val]
            if isinstance(val, dict):
                return list(val.keys())
            return []

        with self._lock:
            for d in diffs:
                file_path = _gv(d, "file_path", "") or ""
                file_id = self._get_or_create_file_id(file_path)
                self._changelog_rows.append(
                    {
                        "run_uuid": run_uuid or str(run_id),
                        "base_run_uuid": base_run_uuid or str(base_run_id) or None,
                        "file_id": file_id,
                        "file_path": file_path,
                        "entity_id": _gv(d, "entity_id", ""),
                        "entity_name": _gv(d, "entity_name", ""),
                        "entity_type": _gv(d, "entity_type", ""),
                        "change_kind": _gv(d, "change_kind", ""),
                        "changed_fields": _normalize_changed_fields(
                            _gv(d, "changed_fields", [])
                        ),
                        "old_hash": _gv(d, "old_hash", None),
                        "new_hash": _gv(d, "new_hash", None),
                    }
                )

    def get_file_node_history(
        self,
        entity_id: str,
        *,
        limit: int = 50,
        since_completed_at: str | None = None,
        since_run_uuid: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._changelog_with_paths(
            self._reader.get_file_node_history(
                entity_id,
                since_run_uuid=since_run_uuid,
                since_completed_at=since_completed_at,
            )[:limit]
        )

    def _changelog_with_paths(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Ensure ``file_path`` on changelog rows — stored on new rows,
        joined from file_tracking for legacy rows (pre-file_path schema).
        """
        if not rows:
            return rows
        needs_join = [r for r in rows if not r.get("file_path")]
        if not needs_join:
            return rows
        path_by_id: dict[int, str] = {
            row.get("file_id"): path
            for path, row in self._reader.get_all_file_tracking().items()
            if row.get("file_id") is not None
        }
        for r in needs_join:
            r["file_path"] = path_by_id.get(r.get("file_id"), "")
        return rows

    def get_run_file_changelog(self, run_uuid: str) -> list[dict[str, Any]]:
        return self._changelog_with_paths(
            self._reader.get_file_changelog_raw(since_run_uuid=run_uuid)
        )

    def get_file_changelog_raw(
        self,
        rel_path: str,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._changelog_with_paths(
            self._reader.get_file_changelog_raw(
                rel_path=str(rel_path).replace("\\", "/"), since_run_uuid=since
            )
        )

    def prune_file_changelog(self, max_runs: int) -> None:
        """Cap per-file changelog history at the newest ``max_runs`` runs.

        Rows are grouped by ``file_id``; each file keeps only rows whose
        ``run_uuid`` is among that file's ``max_runs`` most recently appended
        distinct runs (table order is append/chronological — ``_flush_changelog``
        appends new rows at the end). The surviving set is rewritten via the
        usual tmp-file + ``commit_patch`` path, then GC cleans orphaned blobs.
        """
        try:
            max_runs = max(int(max_runs), 1)
        except (TypeError, ValueError) as exc:
            LOGGER.debug(
                "changelog_prune_size_invalid",
                max_runs=max_runs,
                error=str(exc),
            )
            self.garbage_collect()
            return

        existing_table = read_ipc_table(self._active_or_empty("file_changelog"))
        if existing_table is not None and existing_table.num_rows > 0:
            rows = existing_table.to_pylist()
            # file_id -> ordered list of distinct run_uuids (append order)
            runs_by_file: dict[int, list[str]] = {}
            for r in rows:
                fid = int(r["file_id"])
                ruuid = r.get("run_uuid") or ""
                seen = runs_by_file.setdefault(fid, [])
                if ruuid not in seen:
                    seen.append(ruuid)
            keep_runs = {
                fid: set(seen[-max_runs:]) for fid, seen in runs_by_file.items()
            }
            kept = [
                r
                for r in rows
                if r.get("run_uuid") in keep_runs.get(int(r["file_id"]), set())
            ]
            if len(kept) < len(rows):
                self._ensure_layout()
                tmp = self._artifact_dir / "file_changelog.tmp.ipc"
                write_simple_ipc(kept, FILE_CHANGELOG_SCHEMA, tmp)
                run_uuid = self.get_latest_run_id() or ""
                self._manager.commit_patch({"file_changelog": tmp}, run_uuid)
                self._reader.invalidate("file_changelog")
                LOGGER.info(
                    "file_changelog_pruned",
                    dropped=len(rows) - len(kept),
                    kept=len(kept),
                    max_runs=max_runs,
                )
        self.garbage_collect()

    # ------------------------------------------------------------------
    # Run Artifacts
    # ------------------------------------------------------------------

    def finalize_run_artifacts(
        self,
        run_internal_id: int,
        artifacts: dict[str, Any],
        blob_config: dict | None = None,
    ) -> None:
        import json as _json

        def _to_json(key: str, val: Any) -> str | None:
            if blob_config is not None:
                cfg = blob_config.get("run_artifacts", {})
                if not cfg.get(key, True):
                    return None
            if val is None:
                return None
            try:
                return _json.dumps(val, ensure_ascii=True, default=str)
            except Exception as exc:
                LOGGER.warning(
                    "run_artifact_json_encode_failed",
                    key=key,
                    run_internal_id=run_internal_id,
                    error=str(exc),
                )
                return None

        run_uuid = self._resolve_run_uuid(run_internal_id)
        if not run_uuid:
            run_uuid = self._reader.get_latest_run_id() or str(run_internal_id)

        # Column-merge semantics: absent/None values preserve the existing
        # row's columns — callers (e.g. `plugins apply`) may update a subset
        # without clobbering telemetry/overviews written by an earlier step.
        # A key explicitly disabled via blob_config is cleared, not preserved.
        _artifact_to_col = {
            "context_overview": "context_overview_json",
            "telemetry_metrics": "telemetry_json",
            "structural_metrics": "structural_json",
            "security_audit": "security_audit_json",
            "artifact_payload": "artifact_payload_json",
            "delta_stats": "delta_stats_json",
            "rule_stats": "rule_stats_json",
            "enrich_profile": "enrich_profile_json",
            "enrich_score": "enrich_score_json",
            "community_review": "community_review_json",
            "plugin_report": "plugin_report_json",
        }

        def _merge(key: str, val: Any) -> str | None:
            if blob_config is not None:
                cfg = blob_config.get("run_artifacts", {})
                if not cfg.get(key, True):
                    return None
            if val is None:
                return existing.get(_artifact_to_col.get(key, f"{key}_json"))
            return _to_json(key, val)

        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            existing = self._reader.get_run_artifacts(run_uuid) or {}
            self._run_artifact_rows.append(
                {
                    "run_uuid": run_uuid,
                    "context_overview_json": _merge(
                        "context_overview", artifacts.get("context_overview")
                    ),
                    "telemetry_json": _merge(
                        "telemetry_metrics", artifacts.get("telemetry_metrics")
                    ),
                    "structural_json": _merge(
                        "structural_metrics", artifacts.get("structural_metrics")
                    ),
                    "security_audit_json": _merge(
                        "security_audit", artifacts.get("security_audit")
                    ),
                    "artifact_payload_json": _merge(
                        "artifact_payload", artifacts.get("artifact_payload")
                    ),
                    "delta_stats_json": _merge(
                        "delta_stats", artifacts.get("delta_stats")
                    ),
                    "rule_stats_json": _merge(
                        "rule_stats", artifacts.get("rule_stats")
                    ),
                    "enrich_profile_json": _merge(
                        "enrich_profile", artifacts.get("enrich_profile")
                    ),
                    "enrich_score_json": _merge(
                        "enrich_score", artifacts.get("enrich_score")
                    ),
                    "community_review_json": _merge(
                        "community_review", artifacts.get("community_review")
                    ),
                    "plugin_report_json": _merge(
                        "plugin_report", artifacts.get("plugin_report")
                    ),
                    "created_at": now,
                }
            )
            self._flush_run_artifacts(run_uuid)

    def get_run_artifacts(self, run_internal_id: int) -> dict[str, Any] | None:
        run_uuid = self._resolve_run_uuid(run_internal_id)
        if not run_uuid:
            run_uuid = self._reader.get_latest_run_id()
        if run_uuid is None:
            return None

        import json as _json

        def _from_json(s: str | None) -> dict | None:
            if not s:
                return None
            try:
                return _json.loads(s)
            except Exception as exc:
                LOGGER.warning(
                    "run_artifact_json_decode_failed",
                    run_uuid=run_uuid,
                    error=str(exc),
                )
                return None

        row = self._reader.get_run_artifacts(run_uuid)
        if not row:
            return None
        return {
            "run_id": run_internal_id,
            "context_overview": _from_json(row.get("context_overview_json")),
            "telemetry_metrics": _from_json(row.get("telemetry_json")),
            "structural_metrics": _from_json(row.get("structural_json")),
            "security_audit": _from_json(row.get("security_audit_json")),
            "artifact_payload": _from_json(row.get("artifact_payload_json")),
            "delta_stats": _from_json(row.get("delta_stats_json")),
            "rule_stats": _from_json(row.get("rule_stats_json")),
            "enrich_profile": _from_json(row.get("enrich_profile_json")),
            "enrich_score": _from_json(row.get("enrich_score_json")),
            "community_review": _from_json(row.get("community_review_json")),
            "plugin_report": _from_json(row.get("plugin_report_json")),
            "created_at": row.get("created_at"),
        }

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search_entities(
        self,
        run_uuid: str,
        query: str,
        *,
        kinds: list[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        import pyarrow.compute as pc

        table = read_ipc_table(self._active_or_empty("agent_views"))
        if table.num_rows == 0:
            return []

        if "." in query:
            mask = pc.equal(table.column("fqn"), query)
        else:
            exact = pc.equal(table.column("name"), query)
            prefix = pc.starts_with(table.column("name"), query)
            mask = pc.or_(exact, prefix)

        if kinds:
            type_masks = [pc.equal(table.column("entity_type"), k) for k in kinds]
            kind_mask = type_masks[0]
            for m in type_masks[1:]:
                kind_mask = pc.or_(kind_mask, m)
            mask = pc.and_(mask, kind_mask)

        result_table = table.filter(mask).slice(0, limit)
        return result_table.to_pylist()

    # ------------------------------------------------------------------
    # GC / maintenance
    # ------------------------------------------------------------------

    def garbage_collect(self) -> int:
        cleaned = self._manager.garbage_collect()
        # Sweep abandoned run-scoped tmp files — writer streams
        # (<name>.tmp.ipc) leaked by patch merges and merge intermediates
        # (<name>.{merged,empty}.<run_uuid>.tmp.ipc) left by crashed runs.
        # A run still marked "running" (or a live writer in this process)
        # may own tmp files, so the sweep only fires when nothing is in flight.
        # The age guard closes the residual window where another process has
        # opened writer streams but not yet committed its "running" run row —
        # a tmp file fresher than _TMP_SWEEP_MIN_AGE_S is left for a later GC.
        running = {
            r.get("run_uuid")
            for r in self._reader.get_all_runs()
            if r.get("status") == "running"
        }
        if not running and not self._writers:
            cutoff = datetime.now(timezone.utc).timestamp() - _TMP_SWEEP_MIN_AGE_S
            swept = failed = skipped_fresh = 0
            for tmp in self._artifact_dir.glob("*.tmp.ipc"):
                try:
                    if tmp.stat().st_mtime > cutoff:
                        skipped_fresh += 1
                        continue
                    tmp.unlink()
                    swept += 1
                except OSError as exc:
                    LOGGER.debug(
                        "gc_tmp_unlink_failed",
                        path=str(tmp),
                        error=str(exc),
                    )
                    failed += 1
            if swept or failed or skipped_fresh:
                LOGGER.info(
                    "gc_tmp_sweep",
                    swept=swept,
                    failed=failed,
                    skipped_fresh=skipped_fresh,
                )
            cleaned += swept
        return cleaned

    def update_simple_table(
        self,
        logical_name: str,
        path: Path,
        run_uuid: str | None = None,
    ) -> int:
        """Commit a side table as a new versioned generation."""
        with self._lock:
            resolved_run_uuid = (
                run_uuid or self._reader.get_latest_run_id() or "table_update"
            )
            generation = self._manager.update_simple_table(
                logical_name, path, resolved_run_uuid
            )
            self._reader.invalidate(logical_name)
            return generation

    def commit_simple_table(
        self,
        logical_name: str,
        rows: list[dict[str, Any]],
        schema: Any,
        run_uuid: str | None = None,
    ) -> int:
        """Write rows to a unique tmp IPC and commit them as a versioned generation."""
        from .writer import write_simple_ipc

        self._ensure_layout()
        tmp = self._artifact_dir / f"{logical_name}.{uuid.uuid4().hex[:10]}.tmp.ipc"
        try:
            write_simple_ipc(rows, schema, tmp)
            return self.update_simple_table(logical_name, tmp, run_uuid)
        except Exception as exc:
            LOGGER.debug(
                "simple_table_commit_failed",
                logical_name=logical_name,
                path=str(tmp),
                error=str(exc),
            )
            tmp.unlink(missing_ok=True)
            raise

    def vacuum(self) -> None:
        self.garbage_collect()

    def get_stats(self) -> dict[str, Any]:
        manifest = self._manager.load_manifest()
        active = self._manager.all_active_paths()
        stats: dict[str, Any] = {
            "schema_version": manifest.get("schema_version"),
            "generation": manifest.get("generation", 0),
            "last_run_uuid": manifest.get("last_run_uuid"),
            "tables": {},
        }
        for name, path in active.items():
            try:
                size = path.stat().st_size
                table = read_ipc_table(path)
                stats["tables"][name] = {"size_bytes": size, "rows": table.num_rows}
            except Exception as exc:
                LOGGER.warning(
                    "bundle_stats_table_failed",
                    table=name,
                    path=str(path),
                    error=str(exc),
                )
                stats["tables"][name] = {"size_bytes": 0, "rows": 0}
        return stats

    # ------------------------------------------------------------------
    # Export / Load helpers
    # ------------------------------------------------------------------

    def export_artifact(self, output_zip_path: Path) -> None:
        self._manager.export_artifact(output_zip_path)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _abort_open_writers(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                writers = list(self._writers.values())
                self._writers.clear()
                self._externals_written.clear()
        else:
            writers = list(getattr(self, "_writers", {}).values())
            if hasattr(self, "_writers"):
                self._writers.clear()
            if hasattr(self, "_externals_written"):
                self._externals_written.clear()
        for writer in writers:
            writer.abort()

    def close(self) -> None:
        try:
            self.flush_file_tracking()
        except Exception as exc:
            LOGGER.warning("bundle_close_flush_failed", error=str(exc))
        self._abort_open_writers()
        with _BUNDLE_CACHE_LOCK:
            self._closed = True
            key = str(self._repo_root)
            _BUNDLE_CACHE.pop(key, None)

    def __del__(self) -> None:
        try:
            writers = list(getattr(self, "_writers", {}).values())
            if not writers:
                return
            for writer in writers:
                writer.abort()
            self._writers.clear()
            self._externals_written.clear()
        except Exception as exc:
            LOGGER.debug("bundle_gc_writer_abort_failed", error=str(exc))

    def __repr__(self) -> str:
        return f"BathoBundle(root={self._repo_root!s})"
