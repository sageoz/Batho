"""CLI-facing output helpers with stdout/stderr separation."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from batho.utils.logging import get_logger

logger = get_logger(__name__, component="utils.cli_output")


class CLIOutput:
    """Emit user-facing CLI messages while honoring quiet/json modes."""

    def __init__(self, quiet: bool = False, json_mode: bool = False):
        self.quiet = quiet
        self.json_mode = json_mode
        self._progress_engine: Any = None

    def configure(
        self, *, quiet: bool | None = None, json_mode: bool | None = None
    ) -> None:
        if quiet is not None:
            self.quiet = quiet
        if json_mode is not None:
            self.json_mode = json_mode
        self._progress_engine = None

    def classify(self, message: str) -> str:
        text = message.strip().lower()
        if not text:
            return "info"
        if (
            text.startswith("❌")
            or text.startswith("error")
            or text.startswith("fatal")
        ):
            return "error"
        if text.startswith("⚠") or text.startswith("warning"):
            return "warning"
        if text.startswith("✅") or text.startswith("success"):
            return "success"
        return "info"

    def _supports_color(self, stream: Any) -> bool:
        if self.json_mode:
            return False
        if os.getenv("NO_COLOR"):
            return False
        return hasattr(stream, "isatty") and stream.isatty()

    def _emit(
        self,
        message: str,
        *,
        stream: Any,
        respect_quiet: bool,
        color: str | None = None,
        end: str = "\n",
        flush: bool = False,
    ) -> None:
        if respect_quiet and self.quiet:
            return

        rendered = message
        if color and self._supports_color(stream):
            rendered = f"\x1b[{color}m{message}\x1b[0m"

        print(rendered, file=stream, end=end, flush=flush)

    def success(self, message: str, **data: Any) -> None:
        payload = (
            message if not data else f"{message} {json.dumps(data, sort_keys=True)}"
        )
        self._emit(payload, stream=sys.stdout, respect_quiet=True, color="32")

    def error(self, message: str, **data: Any) -> None:
        payload = (
            message if not data else f"{message} {json.dumps(data, sort_keys=True)}"
        )
        self._emit(payload, stream=sys.stderr, respect_quiet=False, color="31")

    def warning(self, message: str, **data: Any) -> None:
        payload = (
            message if not data else f"{message} {json.dumps(data, sort_keys=True)}"
        )
        self._emit(payload, stream=sys.stderr, respect_quiet=True, color="33")

    def info(self, message: str, **data: Any) -> None:
        payload = (
            message if not data else f"{message} {json.dumps(data, sort_keys=True)}"
        )
        self._emit(payload, stream=sys.stdout, respect_quiet=True)

    def json_response(self, data: dict[str, Any]) -> None:
        self._emit(
            json.dumps(data, indent=2),
            stream=sys.stdout,
            respect_quiet=True,
        )

    def write(
        self,
        message: str,
        *,
        stream: Any | None = None,
        end: str = "\n",
        flush: bool = False,
    ) -> None:
        if stream is not None:
            self._emit(
                message, stream=stream, respect_quiet=False, end=end, flush=flush
            )
            return

        kind = self.classify(message)
        if kind == "error":
            self._emit(
                message,
                stream=sys.stderr,
                respect_quiet=False,
                color="31",
                end=end,
                flush=flush,
            )
        elif kind == "warning":
            self._emit(
                message,
                stream=sys.stderr,
                respect_quiet=True,
                color="33",
                end=end,
                flush=flush,
            )
        elif kind == "success":
            self._emit(
                message,
                stream=sys.stdout,
                respect_quiet=True,
                color="32",
                end=end,
                flush=flush,
            )
        else:
            self._emit(
                message, stream=sys.stdout, respect_quiet=True, end=end, flush=flush
            )

    def _get_progress_engine(self) -> Any:
        """Lazily build (and cache) the progress engine from current output policy."""
        if self._progress_engine is None:
            from batho.core.config import ConfigRootNotSetError, get_config_cached
            from batho.utils.progress import ProgressEngine, ProgressGate

            try:
                cfg = get_config_cached()
            except ConfigRootNotSetError:
                cfg = {}
            except Exception as exc:
                cfg = {}
                logger.debug("progress_config_load_failed", error=str(exc))
            logging_quiet = bool((cfg.get("logging") or {}).get("quiet", False))
            self._progress_engine = ProgressEngine(
                gate=ProgressGate(
                    quiet=self.quiet or logging_quiet,
                    json_mode=self.json_mode,
                ),
                config=cfg.get("progress"),
            )
        return self._progress_engine

    @contextmanager
    def progress(self, total: int, desc: str) -> Iterator[Callable[[int], None]]:
        engine = self._get_progress_engine()
        with engine.phase(desc, total=total) as handle:
            yield handle.update

    @contextmanager
    def progress_indeterminate(self, desc: str, unit: str = "items") -> Iterator[Any]:
        """Phase without a known total; yields a handle with update()/set_total()."""
        engine = self._get_progress_engine()
        with engine.phase(desc, total=None, unit=unit) as handle:
            yield handle
