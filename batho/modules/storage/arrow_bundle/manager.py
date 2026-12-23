"""Arrow Bundle Manager — Generation-MVCC commit, GC, and ZIP export.

Writers commit new Arrow IPC generations atomically by:
  1. Writing to .tmp files
  2. Renaming to .v<N>.ipc
  3. Atomically swapping meta.json to point at new generation

Active readers continue to hold their mmap on the old generation.
Old generations are cleaned by garbage_collect() / batho gc orphans.

Transport ZIP (artifact_<dir>.batho) is produced by export_artifact(),
called exclusively from batho export.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pyarrow as pa
import pyarrow.ipc as ipc
import zstandard as zstd

from batho.utils.file_io import InterProcessLock
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError, is_safe_filename, safe_join

from ..durability import atomic_replace, write_text_atomic
from .schemas import BUNDLE_SCHEMA_VERSION

LOGGER = get_logger(__name__, component="arrow_bundle_manager")
MAX_DECOMPRESS_SIZE = 200 * 1024 * 1024  # 200 MB
MAX_DECOMPRESS_RATIO = 100
_MANIFEST_LOCK_TIMEOUT_S = 30.0
_MANIFEST_LOCK_RETRY_S = 0.01
_FALLBACK_LOCK_FILENAME = ".manifest.lock"

# Matches a generation-stamped Arrow IPC file, e.g. "runs.v1.ipc". Every
# mutable artifact table is written under this naming contract.
_VERSIONED_IPC_RE = re.compile(r"\.v(\d+)\.ipc$")

_TRANSACTION_LOCKS_GUARD = threading.Lock()
_TRANSACTION_LOCKS: dict[Path, threading.RLock] = {}


def _manifest_transaction_lock(lock_path: Path) -> threading.RLock:
    with _TRANSACTION_LOCKS_GUARD:
        lock = _TRANSACTION_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.RLock()
            _TRANSACTION_LOCKS[lock_path] = lock
        return lock


def _resolve_lock_path(artifact_dir: Path, lock_path: Path | None) -> Path:
    if lock_path is not None:
        return Path(lock_path).resolve()
    if artifact_dir.name == "artifact" and artifact_dir.parent.name == ".batho":
        return (artifact_dir.parent / "batho.lock").resolve()
    return (artifact_dir / _FALLBACK_LOCK_FILENAME).resolve()


def _empty_manifest() -> dict[str, Any]:
    return {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": 0,
        "active_files": {},
        "last_run_uuid": None,
    }


def _validate_manifest_shape(manifest: Any) -> None:
    """Validate the manifest object shape; raise RuntimeError on violation."""
    if not isinstance(manifest, dict):
        raise RuntimeError(
            "Invalid artifact manifest: expected a JSON object, "
            f"got {type(manifest).__name__}"
        )
    if "active_files" in manifest and not isinstance(manifest["active_files"], dict):
        raise RuntimeError(
            "Invalid artifact manifest: 'active_files' must be an object mapping "
            f"logical table names to filenames, got "
            f"{type(manifest['active_files']).__name__}"
        )
    active_files = manifest.get("active_files", {})
    for logical_name, filename in active_files.items():
        if not isinstance(logical_name, str) or not isinstance(filename, str):
            raise RuntimeError(
                "Invalid artifact manifest: 'active_files' entries must be "
                "string to string mappings"
            )
    generation = manifest.get("generation", 0)
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 0
    ):
        raise RuntimeError(
            "Invalid artifact manifest: 'generation' must be a non-negative integer"
        )


class BathoBundleManager:
    """Manages .batho/artifact/ working copy — MVCC generation rotation, GC, ZIP export."""

    def __init__(self, artifact_dir: Path, lock_path: Path | None = None) -> None:
        self.artifact_dir = artifact_dir.resolve()
        self.manifest_path = self.artifact_dir / "meta.json"
        self._manifest_cache: dict[str, Any] | None = None
        self._manifest_mtime: int | None = None
        self._manifest_size: int | None = None
        self._manifest_inode: int | None = None
        self._manifest_lock = threading.Lock()
        self._transaction_lock_path = _resolve_lock_path(self.artifact_dir, lock_path)

    def create_layout(self) -> Path:
        """Writer-only layout creation; read paths never call this."""
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        return self.artifact_dir

    @contextmanager
    def _manifest_transaction(self) -> Iterator[None]:
        """Serialize manifest read-modify-write mutations across threads and processes."""
        thread_lock = _manifest_transaction_lock(self._transaction_lock_path)
        with thread_lock:
            self._transaction_lock_path.parent.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + _MANIFEST_LOCK_TIMEOUT_S
            while True:
                lock = InterProcessLock(self._transaction_lock_path)
                try:
                    lock.__enter__()
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(_MANIFEST_LOCK_RETRY_S)
            try:
                yield
            finally:
                lock.__exit__(None, None, None)

    # ------------------------------------------------------------------
    # Manifest
    # ------------------------------------------------------------------

    def load_manifest(self) -> dict[str, Any]:
        """Return a snapshot copy of meta.json; mutations never leak to the cache."""
        with self._manifest_lock:
            if not self.manifest_path.exists():
                self._manifest_cache = None
                self._manifest_mtime = None
                self._manifest_size = None
                self._manifest_inode = None
                return _empty_manifest()
            try:
                stat_res = self.manifest_path.stat()
                mtime = stat_res.st_mtime_ns
                size = stat_res.st_size
                inode = stat_res.st_ino
                if (
                    self._manifest_cache is not None
                    and self._manifest_mtime == mtime
                    and self._manifest_size == size
                    and self._manifest_inode == inode
                ):
                    return copy.deepcopy(self._manifest_cache)

                manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                _validate_manifest_shape(manifest)
                self._manifest_cache = manifest
                self._manifest_mtime = mtime
                self._manifest_size = size
                self._manifest_inode = inode
                return copy.deepcopy(manifest)
            except (json.JSONDecodeError, OSError, RuntimeError) as exc:
                LOGGER.warning(
                    "manifest_load_failed",
                    path=str(self.manifest_path),
                    error=str(exc),
                )
                self._manifest_cache = None
                self._manifest_mtime = None
                self._manifest_size = None
                self._manifest_inode = None
                return _empty_manifest()

    def _write_manifest_atomic(self, manifest: dict[str, Any]) -> None:
        write_text_atomic(self.manifest_path, json.dumps(manifest, indent=2))
        with self._manifest_lock:
            self._manifest_cache = None
            self._manifest_mtime = None
            self._manifest_size = None
            self._manifest_inode = None

    # ------------------------------------------------------------------
    # Commit
    # ------------------------------------------------------------------

    def _validate_logical_name(self, logical_name: str) -> None:
        if not is_safe_filename(logical_name):
            raise PathSecurityError(
                f"Unsafe logical table name rejected: {logical_name!r}"
            )

    def commit_patch(
        self,
        new_streams: dict[str, Path],
        run_uuid: str,
        *,
        extra_meta: dict[str, Any] | None = None,
    ) -> int:
        """Atomically rotate to a new generation of artifact files.

        All mutable tables — including communities and workspace_manifests —
        are stamped as ``<logical_name>.v<N>.ipc`` so a changed generation
        always changes the active path seen by cached readers.
        """
        for logical_name in new_streams:
            self._validate_logical_name(logical_name)
        self.create_layout()
        with self._manifest_transaction():
            manifest = self.load_manifest()
            next_gen = manifest["generation"] + 1
            active_files = dict(manifest.get("active_files", {}))

            for logical_name, tmp_path in new_streams.items():
                stamped = self.artifact_dir / f"{logical_name}.v{next_gen}.ipc"
                shutil.move(str(tmp_path), str(stamped))
                active_files[logical_name] = stamped.name

            manifest["generation"] = next_gen
            manifest["active_files"] = active_files
            manifest["last_run_uuid"] = run_uuid
            manifest["schema_version"] = BUNDLE_SCHEMA_VERSION
            manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
            if extra_meta:
                manifest.update(extra_meta)

            self._write_manifest_atomic(manifest)
        LOGGER.info(
            "bundle_generation_committed", generation=next_gen, run_uuid=run_uuid
        )
        return next_gen

    def update_simple_table(self, logical_name: str, path: Path, run_uuid: str) -> int:
        """Commit a side-table as a new generation (returns the new generation)."""
        return self.commit_patch({logical_name: path}, run_uuid)

    def normalize_active_tables(self) -> dict[str, Any]:
        """Stamp any non-versioned active table files and rewrite the manifest."""
        if not self.artifact_dir.is_dir():
            return _empty_manifest()
        with self._manifest_transaction():
            manifest = self.load_manifest()
            generation = int(manifest.get("generation", 0) or 0)
            active_files = dict(manifest.get("active_files", {}))
            changed = False
            for logical_name, fname in list(active_files.items()):
                if _VERSIONED_IPC_RE.search(fname):
                    continue
                self._validate_logical_name(logical_name)
                src = self.artifact_dir / fname
                if not src.is_file():
                    continue
                stamped_name = f"{logical_name}.v{generation}.ipc"
                dest = self.artifact_dir / stamped_name
                if src.resolve() != dest.resolve():
                    src.replace(dest)
                active_files[logical_name] = stamped_name
                changed = True
            if changed:
                manifest["active_files"] = active_files
                self._write_manifest_atomic(manifest)
            return copy.deepcopy(manifest)

    # ------------------------------------------------------------------
    # Active file path lookup
    # ------------------------------------------------------------------

    def active_path(self, logical_name: str) -> Path | None:
        """Return the active .vN.ipc path for a logical table, or None."""
        manifest = self.load_manifest()
        fname = manifest.get("active_files", {}).get(logical_name)
        if not fname:
            return None
        p = self.artifact_dir / fname
        return p if p.exists() else None

    def all_active_paths(self) -> dict[str, Path]:
        manifest = self.load_manifest()
        result = {}
        for name, fname in manifest.get("active_files", {}).items():
            p = self.artifact_dir / fname
            if p.exists():
                result[name] = p
        return result

    # ------------------------------------------------------------------
    # Garbage collection
    # ------------------------------------------------------------------

    def garbage_collect(self) -> int:
        """Delete orphaned .vN.ipc files not referenced by active_files.

        Returns number of files deleted.
        """
        if not self.artifact_dir.is_dir():
            return 0
        with self._manifest_transaction():
            manifest = self.load_manifest()
            current_gen = manifest.get("generation", 0)
            active = set(manifest.get("active_files", {}).values())
            active.add("meta.json")
            cleaned = 0

            for p in self.artifact_dir.glob("*.ipc"):
                if p.name not in active:
                    match = _VERSIONED_IPC_RE.search(p.name)
                    if not match:
                        # Scratch files (e.g. *.tmp.ipc) are not active tables
                        # and are swept by the bundle-level tmp cleanup.
                        continue
                    try:
                        file_gen = int(match.group(1))
                        if file_gen == current_gen + 1:
                            continue  # Skip files from the currently committing generation
                    except ValueError as exc:
                        LOGGER.debug(
                            "bundle_gc_generation_parse_failed",
                            file=p.name,
                            error=str(exc),
                        )
                    try:
                        p.unlink()
                        cleaned += 1
                    except PermissionError as exc:
                        LOGGER.warning(
                            "bundle_gc_unlink_failed",
                            path=str(p),
                            error=str(exc),
                        )

        LOGGER.info("bundle_gc_complete", deleted=cleaned)
        return cleaned

    # ------------------------------------------------------------------
    # ZIP export (transport artifact)
    # ------------------------------------------------------------------

    def export_artifact(
        self, output_zip_path: Path, bsg_current_dir: Path | None = None
    ) -> None:
        """Pack active-generation files into a transport ZIP with zstd-compressed IPC members.

        Called exclusively by batho export. The ZIP contains:
          manifest.json       — bundle manifest (active_files retains on-disk
                                filenames, e.g. "runs.v1.ipc", NOT zip member
                                names, so unpack can restore MVCC naming)
          <name>.ipc.zst      — zstd-compressed artifact IPC for each active table
          bsg/<name>.ipc.zst  — zstd-compressed bsg/current/ IPC files (if present)
        """
        manifest = self.load_manifest()
        active: dict[str, Path] = {}
        for logical_name, fname in manifest.get("active_files", {}).items():
            local_path = self.artifact_dir / fname
            if local_path.exists():
                active[logical_name] = local_path

        if not active:
            raise RuntimeError(
                "No active artifact files to export. Run batho build first."
            )

        output_zip_path.parent.mkdir(parents=True, exist_ok=True)
        cctx = zstd.ZstdCompressor(level=3)

        # Collect bsg/current/ plain .ipc files if directory exists
        bsg_files: dict[str, str] = {}
        bsg_ipc_paths: dict[str, Path] = {}
        if bsg_current_dir is not None and bsg_current_dir.is_dir():
            for ipc_file in sorted(bsg_current_dir.glob("*.ipc")):
                logical = ipc_file.stem  # e.g. 'entities'
                bsg_files[logical] = f"bsg/{logical}.ipc.zst"
                bsg_ipc_paths[logical] = ipc_file

        with zipfile.ZipFile(
            output_zip_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
        ) as zf:
            # Preserve the original on-disk active_files mapping (e.g.
            # "runs": "runs.v1.ipc", "communities": "communities.v3.ipc") so
            # that unpack_artifact can restore the correct MVCC-stamped
            # filenames. ZIP member names are derived from the logical name
            # and are self-describing; they must NOT overwrite active_files.
            export_manifest = dict(manifest)
            if bsg_files:
                export_manifest["bsg_files"] = bsg_files
            zf.writestr("manifest.json", json.dumps(export_manifest, indent=2))

            for logical_name, local_path in active.items():
                size = local_path.stat().st_size
                with local_path.open("rb") as f_in:
                    with zf.open(f"{logical_name}.ipc.zst", "w") as f_out:
                        cctx.copy_stream(f_in, f_out, size=size)

            for logical_name, ipc_path in bsg_ipc_paths.items():
                size = ipc_path.stat().st_size
                with ipc_path.open("rb") as f_in:
                    with zf.open(f"bsg/{logical_name}.ipc.zst", "w") as f_out:
                        cctx.copy_stream(f_in, f_out, size=size)

        LOGGER.info(
            "artifact_exported",
            dest=str(output_zip_path),
            tables=len(active),
            bsg_tables=len(bsg_ipc_paths),
        )

    # ------------------------------------------------------------------
    # ZIP unpack (batho load)
    # ------------------------------------------------------------------

    def unpack_artifact(
        self, zip_path: Path, bsg_target_dir: Path | None = None
    ) -> dict[str, Any]:
        """Unpack a transport ZIP into artifact_dir as plain .ipc files.

        If bsg_target_dir is provided and the ZIP contains bsg/ members,
        they are decompressed as plain .ipc files into bsg_target_dir.

        Returns the manifest dict from the ZIP.
        """
        self.create_layout()
        with self._manifest_transaction():
            return self._unpack_artifact_locked(zip_path, bsg_target_dir)

    def _unpack_artifact_locked(
        self, zip_path: Path, bsg_target_dir: Path | None
    ) -> dict[str, Any]:
        dctx = zstd.ZstdDecompressor()
        staged: list[tuple[Path, Path]] = []
        active_files: dict[str, str] = {}
        bsg_extracted: list[str] = []
        generation = 1

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                if "manifest.json" not in names:
                    raise RuntimeError(
                        f"Invalid artifact: manifest.json missing in {zip_path}"
                    )

                manifest_info = zf.getinfo("manifest.json")
                max_manifest_size = 10 * 1024 * 1024  # 10 MB
                if manifest_info.file_size > max_manifest_size:
                    raise RuntimeError(
                        f"manifest.json size {manifest_info.file_size} bytes exceeds "
                        f"maximum limit of {max_manifest_size} bytes"
                    )
                try:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RuntimeError(
                        f"Invalid artifact manifest JSON in {zip_path}: {exc}"
                    ) from exc
                _validate_manifest_shape(manifest)
                schema_ver = manifest.get("schema_version", "")
                if schema_ver != BUNDLE_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Bundle schema mismatch: found {schema_ver!r}, "
                        f"expected {BUNDLE_SCHEMA_VERSION!r}. "
                        "Rebuild with: batho build --full"
                    )

                generation = manifest.get("generation", 1)
                manifest_active = manifest.get("active_files", {})

                for member in names:
                    if member == "manifest.json":
                        continue
                    if not member.endswith(".ipc.zst"):
                        continue

                    if member.startswith("bsg/"):
                        logical = member[len("bsg/") :].replace(".ipc.zst", "")
                        if not is_safe_filename(logical):
                            raise PathSecurityError(
                                f"Unsafe ZIP member path detected: {member}"
                            )
                    else:
                        logical_name = member.replace(".ipc.zst", "")
                        if not is_safe_filename(logical_name):
                            raise PathSecurityError(
                                f"Unsafe ZIP member path detected: {member}"
                            )

                    compressed_size = zf.getinfo(member).compress_size
                    try:
                        chunks = []
                        total_size = 0
                        with zf.open(member) as compressed_stream:
                            with dctx.stream_reader(compressed_stream) as reader:
                                while True:
                                    chunk = reader.read(65536)
                                    if not chunk:
                                        break
                                    total_size += len(chunk)
                                    if total_size > MAX_DECOMPRESS_SIZE:
                                        raise RuntimeError(
                                            "Decompressed size exceeded maximum limit "
                                            f"of {MAX_DECOMPRESS_SIZE} bytes"
                                        )
                                    if total_size > 1024 * 1024:  # > 1 MB
                                        ratio = total_size / max(1, compressed_size)
                                        if ratio > MAX_DECOMPRESS_RATIO:
                                            raise RuntimeError(
                                                f"Decompression ratio {ratio:.1f}x exceeded "
                                                f"safety threshold of {MAX_DECOMPRESS_RATIO}x"
                                            )
                                    chunks.append(chunk)
                        raw_ipc = b"".join(chunks)
                    except Exception as exc:
                        raise RuntimeError(
                            f"Failed to decompress ZIP member {member}: {exc}"
                        ) from exc

                    if member.startswith("bsg/"):
                        # bsg/current/ plain .ipc files
                        if bsg_target_dir is not None:
                            bsg_target_dir.mkdir(parents=True, exist_ok=True)
                            dest = safe_join(bsg_target_dir, f"{logical}.ipc")
                            tmp = dest.with_name(
                                f".{dest.name}.unpack.{uuid.uuid4().hex[:8]}.tmp"
                            )
                            tmp.write_bytes(raw_ipc)
                            staged.append((tmp, dest))
                            bsg_extracted.append(logical)
                    else:
                        # Recover the original on-disk filename from the export
                        # manifest's active_files. Versioned names (the only
                        # writable contract) survive the round-trip; every other
                        # shape — including legacy plain names — is stamped with
                        # the manifest generation so all tables stay versioned.
                        original_name = manifest_active.get(logical_name, "")
                        if original_name.endswith(".zst"):
                            original_name = original_name[:-4]
                        if (
                            original_name
                            and is_safe_filename(original_name)
                            and _VERSIONED_IPC_RE.search(original_name)
                        ):
                            dest_name = original_name
                        else:
                            dest_name = f"{logical_name}.v{generation}.ipc"
                        dest = safe_join(self.artifact_dir, dest_name)
                        tmp = dest.with_name(
                            f".{dest.name}.unpack.{uuid.uuid4().hex[:8]}.tmp"
                        )
                        tmp.write_bytes(raw_ipc)
                        staged.append((tmp, dest))
                        active_files[logical_name] = dest_name

            # Every payload was validated and staged; publish atomically and
            # write the manifest last so a failed unpack never exposes partial
            # active-table files.
            for tmp, dest in staged:
                atomic_replace(tmp, dest)

            new_manifest = dict(manifest)
            new_manifest["active_files"] = active_files
            self._write_manifest_atomic(new_manifest)
        except BaseException:
            for tmp, _dest in staged:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.warning(
                        "unpack_staging_cleanup_failed",
                        path=str(tmp),
                        error=str(exc),
                    )
            raise

        LOGGER.info(
            "artifact_unpacked",
            source=str(zip_path),
            tables=len(active_files),
            bsg_tables=len(bsg_extracted),
            generation=generation,
        )
        return new_manifest
