"""
batho/utils/file_io.py — Unified file I/O utilities with locking.

Provides consistent file reading and writing operations with:
- Size limits and binary detection
- Encoding normalization
- Durable atomic writes
- Reentrant inter-process locking
- Error handling
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from batho.core.config import get_config_cached
from batho.utils.encoding import normalize_to_utf8
from batho.utils.hash import compute_bytes_hash, is_binary
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="file_io")


def read_file_bytes(
    filepath: str | Path,
    max_size_kb: int | None = None,
    normalize_encoding: bool = True,
    detect_binary: bool = False,
) -> bytes | None:
    """
    Read file bytes with size limit and optional encoding normalization.

    Args:
        filepath: Path to the file to read.
        max_size_kb: Maximum file size in KB. Uses config default if None.
        normalize_encoding: If True, normalizes to UTF-8 with fallback handling.
        detect_binary: If True, returns None for binary files.

    Returns:
        Raw file bytes (normalized if requested), or None if:
        - File cannot be read
        - File exceeds size limit
        - File is binary (if detect_binary=True)
    """
    filepath_str = str(filepath)

    # Get size limit from config if not specified
    if max_size_kb is None:
        max_size_kb = get_config_cached()["indexer"]["max_file_size_kb"]

    try:
        size = os.path.getsize(filepath_str)
        if size > max_size_kb * 1024:
            LOGGER.debug(
                "file_too_large",
                filepath=filepath_str,
                size=size,
                limit=max_size_kb * 1024,
            )
            return None  # Skip oversized files

        # Read raw bytes
        with open(filepath_str, "rb") as f:
            raw = f.read()

        # Binary detection if requested
        if detect_binary and is_binary(raw):
            LOGGER.debug("binary_file_skipped", filepath=filepath_str)
            return None

        # Normalize to UTF-8 if requested
        if normalize_encoding:
            return normalize_to_utf8(raw)

        return raw

    except OSError as exc:
        LOGGER.debug("file_read_error", filepath=filepath_str, error=str(exc))
        return None


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync after atomic rename (unsupported on Windows)."""
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError as exc:
        LOGGER.debug(
            "directory_fsync_failed",
            directory=str(directory),
            stage="open",
            error=str(exc),
        )
        return
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        LOGGER.debug(
            "directory_fsync_failed",
            directory=str(directory),
            stage="fsync",
            error=str(exc),
        )
    finally:
        try:
            os.close(dir_fd)
        except OSError as exc:
            LOGGER.debug(
                "directory_fsync_close_failed",
                directory=str(directory),
                error=str(exc),
            )


def write_atomically(
    path: str | Path,
    content: str | bytes | dict[str, Any],
    *,
    is_json: bool = False,
    encoding: str = "utf-8",
    indent: int | None = 2,
    ensure_parent: bool = True,
) -> bool:
    """
    Write content to file atomically with durability.

    Creates a temporary file, writes and fsyncs content, then renames to avoid
    partial writes, and fsyncs the parent directory where supported.

    Args:
        path: Target file path.
        content: Content to write (string, bytes, or dict for JSON).
        is_json: If True, serializes content as JSON.
        encoding: Text encoding (used for string content).
        indent: JSON indentation level.
        ensure_parent: If True, creates parent directories.

    Returns:
        True if write succeeded, False otherwise.
    """
    path = Path(path)
    tmp_path = None

    try:
        # Ensure parent directory exists
        if ensure_parent:
            path.parent.mkdir(parents=True, exist_ok=True)

        # Prepare content
        if is_json:
            if isinstance(content, dict):
                text_content = json.dumps(content, indent=indent, ensure_ascii=False)
            else:
                text_content = json.dumps(
                    json.loads(content), indent=indent, ensure_ascii=False
                )
            bytes_content = text_content.encode(encoding)
        elif isinstance(content, bytes):
            bytes_content = content
        else:
            bytes_content = str(content).encode(encoding)

        # Check target permissions to preserve them
        original_mode = None
        if path.exists():
            try:
                original_mode = path.stat().st_mode & 0o7777
            except OSError as exc:
                LOGGER.debug(
                    "original_mode_stat_failed",
                    path=str(path),
                    error=str(exc),
                )

        # Write to temporary file with a unique name
        tmp_path = path.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")

        with open(tmp_path, "wb") as f:
            f.write(bytes_content)
            f.flush()
            os.fsync(f.fileno())

        if original_mode is not None:
            try:
                os.chmod(tmp_path, original_mode)
            except OSError as exc:
                LOGGER.debug(
                    "temp_file_chmod_failed",
                    temp_path=str(tmp_path),
                    error=str(exc),
                )

        # Atomic rename
        tmp_path.replace(path)
        tmp_path = None

        _fsync_directory(path.parent)

        LOGGER.debug("file_written_atomically", path=str(path))
        return True

    except (OSError, json.JSONDecodeError, TypeError) as exc:
        LOGGER.warning("atomic_write_failed", path=str(path), error=str(exc))
        # Clean up temp file if it exists
        if tmp_path is not None:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as cleanup_exc:
                LOGGER.debug(
                    "temp_file_cleanup_failed",
                    temp_path=str(tmp_path),
                    error=str(cleanup_exc),
                )
        return False


class _HeldLock:
    """Process-local record of a held lock file."""

    __slots__ = ("owner_thread", "depth", "fd", "backend")

    def __init__(self, owner_thread: int, fd: Any, backend: str) -> None:
        self.owner_thread = owner_thread
        self.depth = 1
        self.fd = fd
        self.backend = backend


class InterProcessLock:
    """An advisory file lock to prevent concurrent build/patch runs on the same repository."""

    _acquired_paths: set[Path] = set()
    _held_locks: dict[Path, _HeldLock] = {}
    _registry_lock = threading.Lock()

    def __init__(self, lock_file_path: Path | str) -> None:
        self.lock_file_path = Path(lock_file_path).resolve()
        self.fd: Any = None
        self._acquire_count = 0

    def _close_fd(self, fd: Any, operation: str) -> None:
        if fd is None:
            return
        try:
            fd.close()
        except Exception as exc:
            LOGGER.debug(
                "lock_release_failed",
                operation=operation,
                path=str(self.lock_file_path),
                error=str(exc),
            )

    def _acquire_os_lock(self) -> tuple[Any, str]:
        try:
            import fcntl
        except ImportError:
            pass
        else:
            fd = open(self.lock_file_path, "w")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._close_fd(fd, "acquire_failure")
                raise RuntimeError(
                    "Another Batho process is already running on this repository."
                ) from None
            except BaseException:
                self._close_fd(fd, "acquire_failure")
                raise
            return fd, "fcntl"

        try:
            import msvcrt
        except ImportError:
            # Basic lock-file checking fallback if neither is available
            if self.lock_file_path.exists():
                raise RuntimeError(
                    "Another Batho process is already running on this repository."
                )
            self.lock_file_path.touch()
            return None, "fallback"

        fd = open(self.lock_file_path, "w")
        try:
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self._close_fd(fd, "acquire_failure")
            raise RuntimeError(
                "Another Batho process is already running on this repository."
            ) from None
        except BaseException:
            self._close_fd(fd, "acquire_failure")
            raise
        return fd, "msvcrt"

    def _release_os_lock(self, fd: Any, backend: str) -> None:
        if backend == "fcntl":
            import fcntl

            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception as exc:
                    LOGGER.debug(
                        "lock_release_failed",
                        operation="unlock",
                        path=str(self.lock_file_path),
                        error=str(exc),
                    )
                self._close_fd(fd, "close")
            return

        if backend == "msvcrt":
            import msvcrt

            if fd is not None:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception as exc:
                    LOGGER.debug(
                        "lock_release_failed",
                        operation="unlock",
                        path=str(self.lock_file_path),
                        error=str(exc),
                    )
                self._close_fd(fd, "close")
            return

        try:
            if self.lock_file_path.exists():
                self.lock_file_path.unlink()
        except Exception as exc:
            LOGGER.debug(
                "lock_release_failed",
                operation="unlink",
                path=str(self.lock_file_path),
                error=str(exc),
            )

    def __enter__(self) -> InterProcessLock:
        with self._registry_lock:
            held = self._held_locks.get(self.lock_file_path)
            if held is not None:
                if held.owner_thread != threading.get_ident():
                    raise RuntimeError(
                        "This repository lock is already held by another thread."
                    )
                held.depth += 1
                self._acquire_count += 1
                self.fd = held.fd
                return self

            fd, backend = self._acquire_os_lock()
            self._held_locks[self.lock_file_path] = _HeldLock(
                owner_thread=threading.get_ident(),
                fd=fd,
                backend=backend,
            )
            self._acquired_paths.add(self.lock_file_path)
            self.fd = fd
            self._acquire_count += 1
            return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        with self._registry_lock:
            held = self._held_locks.get(self.lock_file_path)
            if held is None or self._acquire_count <= 0:
                LOGGER.debug(
                    "lock_release_skipped",
                    path=str(self.lock_file_path),
                    reason="not_acquired",
                )
                return
            held.depth -= 1
            self._acquire_count -= 1
            if held.depth > 0:
                if self._acquire_count == 0:
                    self.fd = None
                return
            self._held_locks.pop(self.lock_file_path, None)
            self._acquired_paths.discard(self.lock_file_path)
            self.fd = None
            self._release_os_lock(held.fd, held.backend)

    @classmethod
    def is_held_by_current_process(cls, lock_file_path: Path | str) -> bool:
        """Return True when the current process owns the (reentrant) lock."""
        try:
            path = Path(lock_file_path).resolve()
        except (OSError, TypeError, ValueError) as exc:
            LOGGER.debug(
                "lock_self_check_failed",
                path=str(lock_file_path),
                error=str(exc),
            )
            return False
        with cls._registry_lock:
            return path in cls._acquired_paths

    @classmethod
    def is_locked(cls, lock_file_path: Path | str) -> bool:
        """Return True when the lock is held by this process or another process.

        Unlike :meth:`is_locked_by_other`, a lock owned by the calling process
        (e.g. a repair command that acquired the mutation lock before running
        its checkers) counts as locked and creates no lock file when free.
        """
        if cls.is_held_by_current_process(lock_file_path):
            return True
        return cls.is_locked_by_other(lock_file_path)

    @classmethod
    def is_locked_by_other(cls, lock_file_path: Path | str) -> bool:
        try:
            path = Path(lock_file_path).resolve()
            if not path.exists():
                return False
            with cls._registry_lock:
                if path in cls._acquired_paths:
                    return False
            lock = cls(path)
            with lock:
                return False
        except RuntimeError:
            return True
        except Exception as exc:
            LOGGER.debug(
                "lock_status_check_failed",
                path=str(lock_file_path),
                error=str(exc),
            )
            return False
