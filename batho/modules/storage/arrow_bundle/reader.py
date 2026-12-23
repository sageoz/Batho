"""Arrow Bundle Reader — zero-copy memory-mapped reads with O(1) point lookup.

On first access to a logical table:
  1. Reads the active .vN.ipc path from meta.json
  2. Opens it via pa.memory_map (zero-copy)
  3. Builds a numpy offset index: dict[file_id → slice]

Subsequent get_file_artifacts(file_id) calls use the index for O(1) table.slice().
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.ipc as ipc

from batho.utils.logging import get_logger

from .manager import BathoBundleManager

LOGGER = get_logger(__name__, component="arrow_bundle_reader")


class BundleReadError(RuntimeError):
    """Raised when an existing active table cannot be memory-mapped or parsed."""

    def __init__(self, logical_name: str, path: Path, cause: Exception) -> None:
        self.logical_name = logical_name
        self.path = path
        self.cause = cause
        super().__init__(
            f"Failed to read active artifact table {logical_name!r} "
            f"from {path}: {cause}"
        )


class BathoBundleReader:
    """Memory-mapped, zero-copy reader for consolidated Arrow Bundle file artifacts."""

    def __init__(
        self,
        artifact_dir: Path,
        manager: BathoBundleManager | None = None,
    ) -> None:
        self.artifact_dir = artifact_dir.resolve()
        if manager is not None:
            self._manager = manager
        else:
            self._manager = BathoBundleManager(self.artifact_dir)
        self._tables: dict[str, pa.Table] = {}
        self._indices: dict[str, dict[int, slice]] = {}
        self._cached_paths: dict[str, Path | None] = {}
        self._errors: dict[str, BundleReadError] = {}
        self._lock = threading.RLock()

    def read_table(
        self, logical_name: str, *, raise_on_error: bool = False
    ) -> pa.Table:
        """Public read API for a logical artifact table (empty table if absent).

        Missing tables return an empty table; corrupt/unreadable existing tables
        also return an empty table by default for backward compatibility, but the
        failure is recorded and ``raise_on_error=True`` raises ``BundleReadError``.
        """
        table = self._get_table(logical_name)
        if raise_on_error:
            with self._lock:
                error = self._errors.get(logical_name)
            if error is not None:
                raise error
        return table

    def table_error(self, logical_name: str) -> str | None:
        """Return the last read error for *logical_name* (None if absent/healthy)."""
        with self._lock:
            error = self._errors.get(logical_name)
        return str(error) if error is not None else None

    def last_error(self, logical_name: str) -> str | None:
        """Alias for :meth:`table_error`."""
        return self.table_error(logical_name)

    def table_exists(self, logical_name: str) -> bool:
        """Return True when the manifest maps *logical_name* to an existing file."""
        return self._manager.active_path(logical_name) is not None

    def _get_table(self, logical_name: str) -> pa.Table:
        """Lazily memory-map the active IPC file for a logical table."""
        with self._lock:
            active_path = self._manager.active_path(logical_name)

            # Every mutable table is generation-stamped: a new generation
            # changes the active path, so path equality is exact coherence.
            if (
                logical_name in self._tables
                and self._cached_paths.get(logical_name) == active_path
            ):
                return self._tables[logical_name]

            # Invalidate old cache
            self._tables.pop(logical_name, None)
            self._indices.pop(logical_name, None)
            self._cached_paths[logical_name] = active_path

            if active_path is None:
                self._errors.pop(logical_name, None)
                return pa.table({})

            try:
                with pa.memory_map(str(active_path), "r") as mmap:
                    with ipc.open_file(mmap) as reader:
                        table = reader.read_all()

                # Instead of sorting the table, just build the index from the existing data
                # The writer already writes data in sorted file_id order

                self._tables[logical_name] = table
                self._errors.pop(logical_name, None)

                if "file_id" in table.schema.names:
                    self._indices[logical_name] = self._build_offset_index(table)

                return table
            except Exception as exc:
                error = BundleReadError(logical_name, active_path, exc)
                self._errors[logical_name] = error
                LOGGER.warning(
                    "bundle_reader_mmap_failed",
                    table=logical_name,
                    path=str(active_path),
                    error=str(exc),
                )
                return pa.table({})

    def _build_offset_index(self, table: pa.Table) -> dict[int, Any]:
        """Build dict[file_id → slice | list[slice]] for O(1) row lookup.

        Preserves zero-copy by indexing chunks directly without copying or sorting the table.
        """
        if table.num_rows == 0:
            return {}

        file_ids = (
            table.column("file_id").combine_chunks().to_numpy(zero_copy_only=False)
        )
        if len(file_ids) == 0:
            return {}

        diffs = np.where(file_ids[:-1] != file_ids[1:])[0] + 1
        starts = np.insert(diffs, 0, 0)
        ends = np.append(diffs, len(file_ids))

        index: dict[int, Any] = {}
        for s, e in zip(starts, ends):
            fid = int(file_ids[s])
            sl = slice(int(s), int(e))
            if fid not in index:
                index[fid] = sl
            else:
                prev = index[fid]
                if isinstance(prev, slice):
                    index[fid] = [prev, sl]
                else:
                    prev.append(sl)

        return index

    def _slice_for_file(self, logical_name: str, file_id: int) -> list[dict[str, Any]]:
        with self._lock:
            table = self._get_table(logical_name)
            if table.num_rows == 0:
                return []
            loc = self._indices.get(logical_name, {}).get(file_id)
            if loc is None:
                return []
            if isinstance(loc, slice):
                sliced = table.slice(loc.start, loc.stop - loc.start)
                return sliced.to_pylist()
            elif isinstance(loc, list):
                rows: list[dict[str, Any]] = []
                for sl in loc:
                    sliced = table.slice(sl.start, sl.stop - sl.start)
                    rows.extend(sliced.to_pylist())
                return rows
            return []

    # ------------------------------------------------------------------
    # File artifact reads
    # ------------------------------------------------------------------

    def get_file_artifacts_by_id(
        self,
        file_id: int,
        *,
        include_storage: bool = False,
    ) -> dict[str, Any]:
        """O(1) extraction of agent/rels (and optionally storage) for a single file."""
        result: dict[str, Any] = {
            "file_id": file_id,
            "agent_view": self._slice_for_file("agent_views", file_id),
            "rels_view": self._slice_for_file("rels_views", file_id),
        }
        if include_storage:
            result["storage_view"] = self._slice_for_file("storage_views", file_id)
        return result

    def get_all_file_ids(self) -> list[int]:
        """Return all known file_ids from file_tracking."""
        table = self._get_table("file_tracking")
        if table.num_rows == 0:
            return []
        return table.column("file_id").to_pylist()

    def get_all_file_hashes(self) -> dict[str, str]:
        """Return dict[file_path → content_hash] from file_tracking."""
        table = self._get_table("file_tracking")
        if table.num_rows == 0:
            return {}
        paths = table.column("file_path").to_pylist()
        hashes = table.column("content_hash").to_pylist()
        return dict(zip(paths, hashes))

    def get_all_file_tracking(self) -> dict[str, dict[str, Any]]:
        """Return dict[file_path → tracking_row] from file_tracking."""
        table = self._get_table("file_tracking")
        if table.num_rows == 0:
            return {}
        rows = table.to_pylist()
        return {row["file_path"]: row for row in rows}

    def get_file_tracking(self, file_path: str) -> dict[str, Any] | None:
        """Return single file_tracking row for a path."""
        file_path = str(file_path).replace("\\", "/")
        table = self._get_table("file_tracking")
        if table.num_rows == 0:
            return None
        import pyarrow.compute as pc

        mask = pc.equal(table.column("file_path"), file_path)
        sliced = table.filter(mask)
        if sliced.num_rows == 0:
            return None
        return sliced.to_pylist()[0]

    def get_unindexed_files_with_details(self) -> list[dict[str, Any]]:
        """Return file_tracking rows where is_indexed is False."""
        table = self._get_table("file_tracking")
        if table.num_rows == 0:
            return []
        import pyarrow.compute as pc

        mask = pc.equal(table.column("is_indexed"), False)
        return table.filter(mask).to_pylist()

    def file_id_for_path(self, file_path: str) -> int | None:
        """Look up file_id for a given path."""
        row = self.get_file_tracking(str(file_path).replace("\\", "/"))
        return row["file_id"] if row else None

    # ------------------------------------------------------------------
    # Run reads
    # ------------------------------------------------------------------

    def get_all_runs(self) -> list[dict[str, Any]]:
        table = self._get_table("runs")
        if table.num_rows == 0:
            return []
        return table.to_pylist()

    def get_manifest(self) -> dict[str, Any]:
        return self._manager.load_manifest()

    def get_run(self, run_uuid: str) -> dict[str, Any] | None:

        table = self._get_table("runs")
        if table.num_rows == 0:
            return None
        import pyarrow.compute as pc

        mask = pc.equal(table.column("run_uuid"), run_uuid)
        rows = table.filter(mask).to_pylist()
        return rows[0] if rows else None

    def get_latest_run_id(self) -> str | None:
        manifest = self._manager.load_manifest()
        return manifest.get("last_run_uuid")

    def get_run_internal_id(self, run_uuid: str) -> int | None:
        """Return 1-based row position as run_internal_id (Arrow has no autoincrement)."""
        table = self._get_table("runs")
        if table.num_rows == 0:
            return None
        uuids = table.column("run_uuid").to_pylist()
        try:
            return uuids.index(run_uuid) + 1
        except ValueError:
            return None

    # ------------------------------------------------------------------
    # Changelog reads
    # ------------------------------------------------------------------

    def get_file_changelog_raw(
        self,
        rel_path: str | None = None,
        since_run_uuid: str | None = None,
    ) -> list[dict[str, Any]]:
        if rel_path is not None:
            rel_path = str(rel_path).replace("\\", "/")
        table = self._get_table("file_changelog")
        if table.num_rows == 0:
            return []

        import pyarrow.compute as pc

        if rel_path is not None:
            # Prefer the denormalized file_path column — it resolves history
            # even for files deleted since (they leave file_tracking, so a
            # file_id lookup would miss). Legacy tables lack the column.
            if "file_path" in table.schema.names:
                mask = pc.equal(table.column("file_path"), rel_path)
            else:
                file_id = self.file_id_for_path(rel_path)
                if file_id is None:
                    return []
                mask = pc.equal(table.column("file_id"), file_id)
            table = table.filter(mask)

        if since_run_uuid is not None:
            mask2 = pc.equal(table.column("run_uuid"), since_run_uuid)
            table = table.filter(mask2)

        return table.to_pylist()

    def get_file_node_history(
        self,
        entity_id: str,
        *,
        since_run_uuid: str | None = None,
        since_completed_at: str | None = None,
    ) -> list[dict[str, Any]]:
        table = self._get_table("file_changelog")
        if table.num_rows == 0:
            return []
        import pyarrow.compute as pc

        mask = pc.equal(table.column("entity_id"), entity_id)
        result = table.filter(mask)
        rows = result.to_pylist()

        runs = self.get_all_runs()
        run_times = {
            r.get("run_uuid"): r.get("completed_at", "") or r.get("started_at", "")
            for r in runs
        }

        threshold = since_completed_at
        if since_run_uuid and not threshold:
            threshold = run_times.get(since_run_uuid)

        if threshold:
            rows = [
                r for r in rows if run_times.get(r.get("run_uuid", ""), "") >= threshold
            ]

        return rows

    # ------------------------------------------------------------------
    # Run artifacts reads
    # ------------------------------------------------------------------

    def get_run_artifacts(self, run_uuid: str) -> dict[str, Any] | None:
        table = self._get_table("run_artifacts")
        if table.num_rows == 0:
            return None
        import pyarrow.compute as pc

        mask = pc.equal(table.column("run_uuid"), run_uuid)
        rows = table.filter(mask).to_pylist()
        return rows[0] if rows else None

    def get_workspace_manifests(self) -> list[dict[str, Any]]:
        """Workspace identity + declared-dependency rows (scope='workspace'/'dependency').

        Returns [] when the table is absent (pre-workspace_manifests artifacts)
        so callers can degrade to prefix-only classification.
        """
        table = self._get_table("workspace_manifests")
        if table.num_rows == 0:
            return []
        return table.to_pylist()

    # ------------------------------------------------------------------
    # Invalidation (after a new generation is committed)
    # ------------------------------------------------------------------

    def invalidate(self, logical_name: str | None = None) -> None:
        """Drop cached table so next access re-mmaps the new generation."""
        with self._lock:
            if logical_name is None:
                self._tables.clear()
                self._indices.clear()
                self._cached_paths.clear()
                self._errors.clear()
            else:
                self._tables.pop(logical_name, None)
                self._indices.pop(logical_name, None)
                self._cached_paths.pop(logical_name, None)
                self._errors.pop(logical_name, None)
