"""batho/modules/dependency/resolution_cache.py — Flat-file msgpack dependency cache."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

import msgpack

from batho.utils.logging import get_logger

logger = get_logger(__name__, component="dependency")


class ResolutionCache:
    """Flat-file msgpack cache for indexed dependency symbols.

    Keyed by ``(package_name, version, manager, scope)`` hash and stored in the
    project's unified cache directory. Thread-safe with file locking support.
    """

    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self.dep_dir = self.cache_dir / "dep"
        self._lock = threading.RLock()
        self._metadata_cache: dict[str, Any] = {}
        self._metadata_loaded = False
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        self.dep_dir.mkdir(parents=True, exist_ok=True)

    def get_symbols(
        self, pkg: str, version: str, manager: str, scope: str = ""
    ) -> dict[str, list[str]] | None:
        """Retrieve cached symbols for a package."""
        pkg_hash = self._compute_pkg_hash(pkg, version, manager, scope)
        cache_file = self.dep_dir / f"{pkg_hash}.msgpack"

        if cache_file.exists():
            try:
                with open(cache_file, "rb") as f:
                    return msgpack.unpackb(f.read())
            except Exception as exc:
                logger.debug(
                    "resolution_cache_read_failed",
                    package=pkg,
                    cache_file=str(cache_file),
                    error=str(exc),
                )
        return None

    def put_symbols(
        self,
        pkg: str,
        version: str,
        manager: str,
        symbols: dict[str, list[str]],
        scope: str = "",
    ) -> None:
        """Store symbols for a package in the cache (thread-safe, atomic write)."""
        with self._lock:
            pkg_hash = self._compute_pkg_hash(pkg, version, manager, scope)
            cache_file = self.dep_dir / f"{pkg_hash}.msgpack"

            try:
                fd, tmp_path = tempfile.mkstemp(
                    dir=self.dep_dir, prefix=f"{pkg_hash}.", suffix=".tmp"
                )
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(msgpack.packb(symbols))
                    os.replace(tmp_path, str(cache_file))
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError as unlink_exc:
                        logger.debug(
                            "resolution_cache_tmp_unlink_failed",
                            tmp_path=tmp_path,
                            error=str(unlink_exc),
                        )
                    raise
            except Exception as exc:
                logger.debug(
                    "resolution_cache_write_failed",
                    package=pkg,
                    cache_file=str(cache_file),
                    error=str(exc),
                )

    def _load_metadata_cache(self) -> dict[str, Any]:
        """Lazy-load metadata cache into memory."""
        if self._metadata_loaded:
            return self._metadata_cache

        cache_file = self.cache_dir / "project_metadata.msgpack"
        if cache_file.exists():
            try:
                with open(cache_file, "rb") as f:
                    self._metadata_cache = msgpack.unpackb(f.read()) or {}
            except Exception as exc:
                logger.debug(
                    "resolution_cache_metadata_load_failed",
                    cache_file=str(cache_file),
                    error=str(exc),
                )
                self._metadata_cache = {}
        self._metadata_loaded = True
        return self._metadata_cache

    def get_project_metadata(
        self, manifest_path: str, manifest_hash: str
    ) -> dict[str, str] | None:
        """Retrieve cached project metadata if manifest hasn't changed."""
        with self._lock:
            data = self._load_metadata_cache()
            entry = data.get(manifest_path)
            if entry and entry.get("hash") == manifest_hash:
                return entry.get("metadata")
            return None

    def put_project_metadata(
        self,
        manifest_path: str,
        manifest_hash: str,
        metadata: dict[str, str],
    ) -> None:
        """Store project metadata keyed by manifest path and hash."""
        with self._lock:
            cache_file = self.cache_dir / "project_metadata.msgpack"
            data = self._load_metadata_cache()
            data[manifest_path] = {"hash": manifest_hash, "metadata": metadata}
            self._metadata_cache = data

            try:
                fd, tmp_path = tempfile.mkstemp(
                    dir=self.cache_dir, prefix="project_metadata.", suffix=".tmp"
                )
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(msgpack.packb(data))
                    os.replace(tmp_path, str(cache_file))
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError as unlink_exc:
                        logger.debug(
                            "resolution_cache_tmp_unlink_failed",
                            tmp_path=tmp_path,
                            error=str(unlink_exc),
                        )
                    raise
            except Exception as exc:
                logger.debug(
                    "resolution_cache_metadata_write_failed",
                    cache_file=str(cache_file),
                    error=str(exc),
                )

    def _compute_pkg_hash(
        self, pkg: str, version: str, manager: str, scope: str = ""
    ) -> str:
        """Deterministic hash for a package identity.

        ``scope`` (the declaring manifest's repo-relative dir) distinguishes
        the same dep/spec resolved from different subproject environments.

        The ``v3:`` prefix invalidates caches written before the Cython/builtin
        callable fix in the Python introspection script (v2 entries lack
        C-extension symbols like pyarrow.schema / numpy.array), and the
        pre-universal-introspection ``{name: [name]}`` fallback stubs before
        that. Old files are simply misses — they are never read with a
        matching hash.
        """
        key = f"v3:{pkg}:{version}:{manager}:{scope}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
