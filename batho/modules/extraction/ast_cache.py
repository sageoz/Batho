"""batho/modules/extraction/ast_cache.py — Disk-persistent AST cache for entities and relationships.

Flat-file msgpack cache with atomic writes and self-describing entries.
Each file path owns one cache entry (last write wins, bounded per path);
content hash and cache variant are validated from the embedded payload.
Stored in .batho/cache/ast/.

Thread-safe within a process, but designed for multiprocessing safety through:
- Atomic file writes (write to temp, then os.replace)
- Self-describing cache files (no central manifest on the write hot path)
- Corrupt entries are logged and removed so the next extraction rewrites them
- Explicit GC/invalidation rebuilds its path index lazily from cache files
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import msgpack

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

from batho.core.schemas import Entity, Relationship, RelationshipType
from batho.utils.logging import get_logger

logger = get_logger(__name__, component="ast_cache")


class AstCache:
    """Disk-persistent msgpack cache for AST extraction results.

    Features:
    - Atomic file writes to prevent corruption on crash/termination
    - Self-describing cache files (metadata embedded in each file)
    - No central manifest on the hot path (eliminates write contention)
    - One entry per file path (variant/content changes overwrite, bounded)
    - Corrupt entries recover by deletion on read, never skip a file forever
    """

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.ast_dir = self.cache_dir / "ast"
        self._manifest_index: dict[str, list[str]] | None = None
        self._lock = threading.RLock()
        self._lock_file_path = self.cache_dir / "ast_manifests.lock"
        self._ensure_dirs()

    @contextlib.contextmanager
    def _lock_manifest(self):
        """Acquire both process-level file lock and thread lock.

        Order: file lock first (blocking I/O outside RLock), then RLock.
        This prevents holding the in-process RLock while blocked waiting
        for a cross-process flock, which would deadlock other threads.
        """
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        lock_file = None
        try:
            lock_file = open(self._lock_file_path, "w")
            try:
                if fcntl:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                elif msvcrt:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            except Exception:
                lock_file.close()
                raise

            with self._lock:
                self._manifest_index = None
                yield
        finally:
            if lock_file is not None:
                try:
                    if fcntl:
                        fcntl.flock(lock_file, fcntl.LOCK_UN)
                    elif msvcrt:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception as unlock_exc:
                    logger.debug(
                        "ast_cache_lock_unlock_failed",
                        lock_file=str(self._lock_file_path),
                        error=str(unlock_exc),
                    )
                lock_file.close()

    def _ensure_dirs(self) -> None:
        self.ast_dir.mkdir(parents=True, exist_ok=True)

    def _load_manifest_for_gc(self) -> dict[str, list[str]]:
        """Lazily build the GC path index by scanning cache files.

        The index is never persisted; the write path only touches the single
        cache file for the entry. Callers that need a stable snapshot hold
        ``_lock_manifest`` across load + deletion.
        """
        with self._lock:
            if self._manifest_index is not None:
                return self._manifest_index
            manifest: dict[str, list[str]] = {}
            for cache_file in sorted(self.ast_dir.glob("*.msgpack")):
                try:
                    with open(cache_file, "rb") as f:
                        data = msgpack.unpackb(f.read())
                    file_path = (
                        data.get("file_path") if isinstance(data, dict) else None
                    )
                except Exception as exc:
                    logger.debug(
                        "ast_cache_manifest_scan_skip",
                        cache_file=str(cache_file),
                        error=str(exc),
                    )
                    continue
                if isinstance(file_path, str):
                    manifest.setdefault(file_path, []).append(cache_file.stem)
            for hashes in manifest.values():
                hashes.sort()
            self._manifest_index = manifest
            return manifest

    def _save_manifest_for_gc(self) -> None:
        """Drop the lazily rebuilt index; the next GC scan reflects disk."""
        with self._lock:
            self._manifest_index = None

    def _compute_key(
        self, file_path: str, content_hash: str = "", variant: str = ""
    ) -> str:
        """Return the path-scoped cache key (one bounded entry per file path)."""
        del content_hash, variant
        return hashlib.sha256(file_path.encode("utf-8")).hexdigest()[:32]

    def _recover_corrupt_entry(
        self,
        file_path: str,
        cache_file: Path,
        error: Exception,
    ) -> None:
        """Log a corrupt cache entry and remove it so the next parse rewrites it."""
        logger.warning(
            "ast_cache_corrupt_entry",
            file_path=file_path,
            cache_file=str(cache_file),
            error=str(error),
        )
        try:
            cache_file.unlink()
        except OSError as unlink_exc:
            logger.debug(
                "ast_cache_corrupt_unlink_failed",
                cache_file=str(cache_file),
                error=str(unlink_exc),
            )
        with self._lock:
            self._manifest_index = None

    def get_ast(
        self,
        file_path: str,
        content_hash: str,
        variant: str | None = None,
        mtime: float | None = None,
    ) -> tuple[list[Entity], list[Relationship]] | None:
        """Retrieve cached AST results for a file.

        Returns None if not cached, stale, corrupt, or expired. A corrupt
        entry is deleted after logging so the file is re-extracted and cached.
        """
        cache_hash = self._compute_key(file_path, content_hash, variant or "")
        cache_file = self.ast_dir / f"{cache_hash}.msgpack"

        if not cache_file.exists():
            return None

        try:
            with open(cache_file, "rb") as f:
                data = msgpack.unpackb(f.read())
        except Exception as e:
            self._recover_corrupt_entry(file_path, cache_file, e)
            return None

        if not isinstance(data, dict):
            self._recover_corrupt_entry(
                file_path,
                cache_file,
                ValueError("cache payload is not a mapping"),
            )
            return None

        cached_file_path = data.get("file_path")
        cached_content_hash = data.get("content_hash")
        cached_variant = data.get("variant", "")
        if (
            cached_file_path != file_path
            or cached_content_hash != content_hash
            or cached_variant != (variant or "")
        ):
            return None

        cached_mtime = data.get("mtime")
        if mtime is not None and cached_mtime is not None and cached_mtime != mtime:
            return None

        expires_at = data.get("expires_at")
        if expires_at is not None and expires_at <= time.time():
            return None

        try:
            entities = [Entity.from_dict(e) for e in data.get("entities", [])]
        except Exception as e:
            self._recover_corrupt_entry(file_path, cache_file, e)
            return None

        rels_raw = data.get("relationships", [])
        relationships: list[Relationship] = []
        unknown_rel_types = 0
        invalid_rel_count = 0
        for r in rels_raw:
            try:
                if not isinstance(r, dict):
                    invalid_rel_count += 1
                    continue
                rel_dict = dict(r)
                if "type" in rel_dict and isinstance(rel_dict["type"], str):
                    try:
                        rel_dict["type"] = RelationshipType[rel_dict["type"]]
                    except KeyError:
                        unknown_rel_types += 1
                        continue
                relationships.append(Relationship(**rel_dict))
            except Exception:
                invalid_rel_count += 1
        if unknown_rel_types or invalid_rel_count:
            logger.warning(
                "ast_cache_relationship_types_skipped",
                file_path=file_path,
                unknown_type_count=unknown_rel_types,
                invalid_count=invalid_rel_count,
            )

        logger.debug("ast_cache_hit", file_path=file_path, variant=variant or "")
        return entities, relationships

    def set_ast(
        self,
        file_path: str,
        content_hash: str,
        variant: str | None,
        entities: list[Entity],
        relationships: list[Relationship],
        mtime: float,
        size: int,
        ttl_days: int = 30,
    ) -> None:
        """Store AST results on disk using atomic write.

        One cache entry per file path: writing a new content hash or variant
        atomically replaces the prior entry, so variant churn stays bounded
        and no manifest update runs on the hot path.
        """
        cache_hash = self._compute_key(file_path, content_hash, variant or "")
        cache_file = self.ast_dir / f"{cache_hash}.msgpack"

        expires_at = None
        if ttl_days > 0:
            expires_at = time.time() + (ttl_days * 86400)

        payload = {
            "file_path": file_path,
            "content_hash": content_hash,
            "variant": variant or "",
            "entities": [e.to_dict(view="agent") for e in entities],
            "relationships": [r.to_dict() for r in relationships],
            "mtime": mtime,
            "size": size,
            "expires_at": expires_at,
        }

        tmp_path = None
        try:
            fd, tmp_path_str = tempfile.mkstemp(
                dir=self.ast_dir, prefix=f"{cache_hash}.tmp.", suffix=".tmp"
            )
            tmp_path = Path(tmp_path_str)
            with os.fdopen(fd, "wb") as f:
                f.write(msgpack.packb(payload))
            os.replace(tmp_path, cache_file)
            tmp_path = None
            with self._lock:
                self._manifest_index = None
            logger.debug("ast_cache_write", file_path=file_path, variant=variant or "")
        except Exception as e:
            logger.debug("ast_cache_write_failed", file_path=file_path, error=str(e))
            if tmp_path is not None:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError as unlink_exc:
                    logger.debug(
                        "ast_cache_tmp_unlink_failed",
                        tmp_path=str(tmp_path),
                        error=str(unlink_exc),
                    )

    def is_stale(self, file_path: str, current_hash: str) -> bool:
        """Check if cached AST for a file is stale (content changed)."""
        cache_hash = self._compute_key(file_path, current_hash, "")
        cache_file = self.ast_dir / f"{cache_hash}.msgpack"
        if not cache_file.exists():
            return True
        try:
            with open(cache_file, "rb") as f:
                data = msgpack.unpackb(f.read())
        except Exception as exc:
            logger.debug(
                "ast_cache_is_stale_read_failed",
                file_path=file_path,
                cache_file=str(cache_file),
                error=str(exc),
            )
            return True
        if not isinstance(data, dict):
            return True
        if data.get("file_path") != file_path:
            return True
        return data.get("content_hash") != current_hash

    def delete_ast(self, file_path: str) -> int:
        """Remove the cached AST entry for a file path.

        Returns:
            Number of cache files deleted.
        """
        cache_hash = self._compute_key(file_path)
        cache_file = self.ast_dir / f"{cache_hash}.msgpack"
        deleted_count = 0
        try:
            if cache_file.exists():
                cache_file.unlink()
                deleted_count = 1
                logger.debug(
                    "ast_cache_deleted",
                    file_path=file_path,
                    cache_file=str(cache_file),
                )
        except OSError as e:
            logger.debug(
                "ast_cache_delete_failed",
                file_path=file_path,
                cache_file=str(cache_file),
                error=str(e),
            )
        with self._lock:
            self._manifest_index = None
        return deleted_count

    def delete_by_path_prefix(self, path_prefix: str) -> int:
        """Delete all AST entries whose file path starts with the given prefix.

        Returns the number of entries deleted from disk.
        """
        if not path_prefix or path_prefix.strip() in ("", "/"):
            return 0

        deleted_count = 0
        with self._lock_manifest():
            manifest = self._load_manifest_for_gc()
            keys_to_delete = [k for k in manifest if k.startswith(path_prefix)]
            for key in keys_to_delete:
                cache_hashes = manifest.pop(key, [])
                for cache_hash in cache_hashes:
                    cache_file = self.ast_dir / f"{cache_hash}.msgpack"
                    try:
                        if cache_file.exists():
                            cache_file.unlink()
                            deleted_count += 1
                    except OSError as unlink_exc:
                        logger.debug(
                            "ast_cache_prefix_unlink_failed",
                            cache_file=str(cache_file),
                            error=str(unlink_exc),
                        )
            if keys_to_delete:
                self._save_manifest_for_gc()
            return deleted_count

    def clear(self, older_than_days: int | None = None) -> int:
        """Clear cached AST entries.

        If older_than_days is provided, only entries older than that (based on
        cache file mtime) are cleared. Otherwise, all entries are cleared.
        Returns the number of files deleted.
        """
        deleted_count = 0
        cutoff = None
        if older_than_days is not None:
            cutoff = time.time() - (older_than_days * 86400)

        with self._lock_manifest():
            for f in self.ast_dir.glob("*.msgpack"):
                try:
                    stat = f.stat()
                    if cutoff is None or stat.st_mtime < cutoff:
                        f.unlink()
                        deleted_count += 1
                except OSError as exc:
                    logger.debug(
                        "ast_cache_clear_unlink_failed",
                        cache_file=str(f),
                        error=str(exc),
                    )
            self._save_manifest_for_gc()
        return deleted_count
