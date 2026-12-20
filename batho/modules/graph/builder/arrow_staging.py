"""batho/modules/graph/builder/arrow_staging.py — staging-directory ownership.

Each live ArrowGraph claims its staging directory through an in-process
token map plus a pid+token owner marker, so constructing a second backend
over the same directory fails fast instead of destroying the first
instance's streams (ARCH-GRAPH-018). Stale artifacts from dead owners are
cleaned; foreign files are never removed.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="arrow_staging")

_STAGING_FILENAMES = (
    "entities.stream.arrow",
    "rels.stream.arrow",
    "entities.arrow",
    "rels.arrow",
)

# Ownership marker written into a claimed staging directory. Live owners are
# tracked in-process by token and cross-process by pid+token so constructing a
# second backend over the same directory fails fast instead of destroying the
# first instance's stream (ARCH-GRAPH-018).
_STAGING_OWNER_FILENAME = ".arrow_graph_owner"
_STAGING_OWNERS_LOCK = threading.Lock()
_ACTIVE_STAGING_OWNERS: dict[Path, str] = {}


class StagingDirInUseError(RuntimeError):
    """Raised when a live ArrowGraph already owns the staging directory."""


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_owner_marker(path: Path) -> tuple[int, str] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return int(raw.get("pid", 0)), str(raw.get("token", ""))
    except (OSError, ValueError, TypeError):
        return None


def _unlink_staging_artifacts(staging_dir: Path) -> None:
    for name in _STAGING_FILENAMES:
        try:
            (staging_dir / name).unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.debug(
                "arrow_staging_artifact_cleanup_failed",
                path=str(staging_dir / name),
                error=str(exc),
            )


def _claim_staging_dir(staging_dir: Path, token: str) -> None:
    owner_path = staging_dir / _STAGING_OWNER_FILENAME
    with _STAGING_OWNERS_LOCK:
        if staging_dir in _ACTIVE_STAGING_OWNERS:
            raise StagingDirInUseError(
                f"ArrowGraph staging directory is already in use by another "
                f"live instance: {staging_dir}"
            )
        if owner_path.exists():
            owner = _read_owner_marker(owner_path)
            if owner is not None:
                owner_pid, owner_token = owner
                if owner_token != token and owner_pid != os.getpid():
                    if _pid_is_alive(owner_pid):
                        raise StagingDirInUseError(
                            f"ArrowGraph staging directory is already in use by "
                            f"another live instance (pid {owner_pid}): "
                            f"{staging_dir}"
                        )
        # No live owner: remove stale artifacts and any stale ownership marker
        # (known files only — foreign content is never touched).
        if staging_dir.exists():
            _unlink_staging_artifacts(staging_dir)
            try:
                owner_path.unlink(missing_ok=True)
            except OSError as exc:
                LOGGER.debug(
                    "arrow_staging_owner_cleanup_failed",
                    path=str(owner_path),
                    error=str(exc),
                )
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(
                owner_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        except FileExistsError as exc:
            raise StagingDirInUseError(
                f"ArrowGraph staging directory is already in use by another "
                f"live instance: {staging_dir}"
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "token": token}, handle)
        except OSError as exc:
            try:
                owner_path.unlink(missing_ok=True)
            except OSError:
                LOGGER.debug(
                    "arrow_staging_owner_unlink_failed",
                    path=str(owner_path),
                    error=str(exc),
                )
            raise
        _ACTIVE_STAGING_OWNERS[staging_dir] = token


def _release_staging_dir(
    staging_dir: Path, token: str, preexisted: bool
) -> None:
    owner_path = staging_dir / _STAGING_OWNER_FILENAME
    with _STAGING_OWNERS_LOCK:
        if _ACTIVE_STAGING_OWNERS.get(staging_dir) == token:
            del _ACTIVE_STAGING_OWNERS[staging_dir]
        owner = _read_owner_marker(owner_path)
        if owner is not None and owner[1] == token:
            try:
                owner_path.unlink(missing_ok=True)
            except OSError as exc:
                LOGGER.debug(
                    "arrow_staging_owner_cleanup_failed",
                    path=str(owner_path),
                    error=str(exc),
                )
        if preexisted:
            _unlink_staging_artifacts(staging_dir)
            try:
                staging_dir.rmdir()
            except OSError:
                LOGGER.debug(
                    "arrow_staging_dir_not_empty", path=str(staging_dir)
                )
        else:
            shutil.rmtree(staging_dir, ignore_errors=True)
