"""batho_plugin/hooks/language_detect.py — ON_FILE_DETECTED language decision.

Wraps the engine detector's strategy seam (``detector.py:405-470``): the hook
decides from pack data (``ext_to_language`` map supplied by the host); when it
cannot decide (unknown extension, no pack data) it returns ``None`` and the
engine falls back to its own strategy chain (extension → special_filename →
shebang → magic bytes → content heuristics — constraint C3: detection
precedes parsing, the engine receives the language as a constructor arg).

The hook NEVER replaces the engine registry (``_EXT_TO_LANG`` stays the
per-file truth — spec §5); packs may extend it.

The engine hot path calls the module-level :func:`detect_language` directly;
:meth:`LanguageDetectHook.on_file_detected` is the dispatch-contract adapter
(timed by ``PluginHost.dispatch``). Direct decisions are timed via
``PluginTelemetry.record_decision`` when a host is active.
"""

from __future__ import annotations

import time
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Mapping

from batho_plugin.api import Stage, StageResult
from batho_plugin.context import PluginContext
from batho_plugin.runtime import get_active_plugin_host

if TYPE_CHECKING:
    from batho_plugin.host import PluginHost

_PLUGIN_ID = "batho_plugin.hooks.language_detect"


def detect_language(
    file_path: str,
    ext_map: Mapping[str, str] | None = None,
    special_names: Mapping[str, str] | None = None,
    *,
    host: "PluginHost | None" = None,
    record_telemetry: bool = True,
) -> str | None:
    """Extension/special-filename language decision from pack data.

    Byte-compatible with the engine detector's first two strategies
    (``detect_by_extension``, ``detect_by_special_filename``) restricted to
    data the packs supply. Returns ``None`` when undecided — the engine then
    applies its full fallback chain (shebang, magic bytes, heuristics).

    Args:
        file_path: Repo-relative path.
        ext_map: ``".py" -> "python"`` style map (pack data).
        special_names: Exact-filename map (``"Dockerfile" -> "dockerfile"``).
        host: Optional host for telemetry; when omitted the context-local
            active host is consulted (no-op when none is bound).
        record_telemetry: Internal flag used by the dispatch adapter so a
            dispatched hook invocation is timed once by ``PluginHost.dispatch``.
    """
    telemetry_host = (
        (host if host is not None else get_active_plugin_host())
        if record_telemetry
        else None
    )
    telemetry = getattr(telemetry_host, "telemetry", None)
    start_ns = time.perf_counter_ns() if telemetry is not None else 0
    try:
        path = PurePosixPath(file_path.replace("\\", "/"))
        name = path.name

        # Engine strategy order is extension → special_filename (detector.py:420):
        # e.g. docker-compose.yml is "yaml" engine-side because extension wins —
        # the hook must decide identically or it diverges on mirrored maps.
        suffix = path.suffix
        if ext_map:
            if suffix and suffix in ext_map:
                return ext_map[suffix]
            if suffix and suffix.lower() in ext_map:
                return ext_map[suffix.lower()]

        if special_names and name in special_names:
            return special_names[name]
        return None
    finally:
        if telemetry is not None:
            telemetry.record_decision(
                _PLUGIN_ID,
                "detect_language",
                time.perf_counter_ns() - start_ns,
            )


class LanguageDetectHook:
    """Hook plugin for ON_FILE_DETECTED (per-file, worker stage)."""

    plugin_id = _PLUGIN_ID
    version = "0.1.0"
    stages = (Stage.ON_FILE_DETECTED,)
    plugin_class = "core"  # class: core — SDK core pack (spec §4.5)
    requires = ("batho_plugin.core",)

    def __init__(self, host: "PluginHost | None" = None) -> None:
        self._host = host

    def bind(self, host: "PluginHost") -> None:
        """Late-bind the host (pack loader calls this after registration)."""
        self._host = host

    def on_file_detected(self, ctx: PluginContext) -> StageResult:
        """Dispatch-contract adapter — engine calls detect_language directly.

        ``PluginHost.dispatch`` times this method; the inner module call opts
        out of decision telemetry so one invocation is never double-counted.
        """
        ext_map = (
            self._host.get_map("ext_to_language") if self._host is not None else {}
        )
        special = (
            self._host.get_map("special_filenames") if self._host is not None else {}
        )
        language = detect_language(
            ctx.file_path, ext_map, special, record_telemetry=False
        )
        return StageResult(
            changed=language is not None,
            detail={"language": language},
        )
