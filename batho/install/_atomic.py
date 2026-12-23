"""batho/install/_atomic — shared atomic text writes for installer state.

Temp file in the destination directory plus ``os.replace`` so a crash never
leaves a torn client config or install receipt.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="install")


def atomic_write_text(path: Path, text: str) -> Path:
    """Write ``text`` to ``path`` atomically; raises on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.debug(
                "atomic_temp_cleanup_failed",
                path=str(tmp_path),
                error=str(exc),
            )
        raise
    return path
