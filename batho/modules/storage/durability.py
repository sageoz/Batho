"""batho/modules/storage/durability.py — fsync-backed atomic write helpers.

Shared by storage components that persist Arrow IPC tables and the bundle
manifest. Directory fsync is best-effort (unsupported on Windows) and logged
as environmental degradation rather than failing the write.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="storage_durability")


def fsync_file(path: Path) -> None:
    """Best-effort fsync of an existing regular file."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError as exc:
        LOGGER.warning("file_fsync_open_failed", path=str(path), error=str(exc))
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        LOGGER.warning("file_fsync_failed", path=str(path), error=str(exc))
    finally:
        try:
            os.close(fd)
        except OSError as exc:
            LOGGER.debug("file_fsync_close_failed", path=str(path), error=str(exc))


def fsync_directory(directory: Path) -> None:
    """Best-effort fsync of a directory after an atomic rename."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError as exc:
        LOGGER.debug(
            "directory_fsync_failed",
            directory=str(directory),
            stage="open",
            error=str(exc),
        )
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        LOGGER.debug(
            "directory_fsync_failed",
            directory=str(directory),
            stage="fsync",
            error=str(exc),
        )
    finally:
        try:
            os.close(fd)
        except OSError as exc:
            LOGGER.debug(
                "directory_fsync_close_failed",
                directory=str(directory),
                error=str(exc),
            )


def atomic_replace(tmp_path: Path, dest_path: Path) -> None:
    """Durably move *tmp_path* over *dest_path* (fsync file, replace, fsync dir)."""
    fsync_file(tmp_path)
    os.replace(str(tmp_path), str(dest_path))
    fsync_directory(dest_path.parent)


def write_text_atomic(path: Path, text: str) -> None:
    """Write *text* to *path* via fsynced temporary file + atomic replace."""
    tmp = path.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
        fsync_directory(path.parent)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.warning(
                "atomic_write_tmp_cleanup_failed",
                path=str(tmp),
                error=str(exc),
            )
        raise
