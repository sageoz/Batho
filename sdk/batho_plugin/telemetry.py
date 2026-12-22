"""batho_plugin/telemetry.py — per-plugin/stage counters for run stats.

Reuses the ``rule_perf`` plumbing shape (match_calls / total_ns / avg_ns) so
the orchestrator can persist plugin telemetry alongside rule telemetry
(PLUGIN_ARCHITECTURE_SPEC §4.4). All timing uses ``time.perf_counter_ns``;
aggregation is deterministic (sorted keys) per the coding practices (§15.7).

Counters are keyed by collision-free ``(plugin_id, stage)`` tuples (never by a
joined string), and ``snapshot()`` preserves both the per-plugin totals
(``plugins``, the v1 contract) and the per-stage breakdown (``stages``).

Spawn-worker plumbing: extraction workers receive a pickled ``PluginHost``
copy, so worker-side hook/decision telemetry would otherwise be discarded when
the worker exits. On pickling, the telemetry assigns a private sink directory;
workers reset their local counters and flush only their deltas there at exit
(``atexit``), and the owner process merges those files into its counters on
the next ``snapshot()`` call. Serial/parent-process recording is unchanged.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)


class PluginTelemetry:
    """Accumulates per-plugin/per-stage call counts and nanoseconds."""

    def __init__(self) -> None:
        self._calls: dict[tuple[str, str], int] = {}
        self._ns: dict[tuple[str, str], int] = {}
        self._changed: dict[tuple[str, str], int] = {}
        self._errors: dict[tuple[str, str], int] = {}
        self._owner_pid = os.getpid()
        self._sink_dir: str | None = None
        self._sink_cleanup_registered = False

    @staticmethod
    def _key(plugin_id: str, stage: str) -> tuple[str, str]:
        return (plugin_id, stage)

    def record(
        self,
        plugin_id: str,
        stage: str,
        ns: int,
        changed: bool = False,
        error: bool = False,
    ) -> None:
        """Record one hook invocation."""
        key = self._key(plugin_id, stage)
        self._calls[key] = self._calls.get(key, 0) + 1
        self._ns[key] = self._ns.get(key, 0) + int(ns)
        if changed:
            self._changed[key] = self._changed.get(key, 0) + 1
        if error:
            self._errors[key] = self._errors.get(key, 0) + 1

    def record_decision(
        self,
        plugin_id: str,
        op: str,
        ns: int,
        *,
        changed: bool = False,
        error: bool = False,
    ) -> None:
        """Record a context-free hook decision (prune / language detection)."""
        key = (plugin_id, op)
        self._calls[key] = self._calls.get(key, 0) + 1
        self._ns[key] = self._ns.get(key, 0) + int(ns)
        if changed:
            self._changed[key] = self._changed.get(key, 0) + 1
        if error:
            self._errors[key] = self._errors.get(key, 0) + 1

    def _ensure_sink_dir(self) -> str:
        if self._sink_dir is None:
            self._sink_dir = tempfile.mkdtemp(prefix="batho_plugin_telemetry_")
            if not self._sink_cleanup_registered:
                atexit.register(shutil.rmtree, self._sink_dir, ignore_errors=True)
                self._sink_cleanup_registered = True
        return self._sink_dir

    def __getstate__(self) -> dict[str, Any]:
        # Pickling to a spawn worker: reserve a shared sink path so the child
        # can flush its delta counters at exit.
        sink_dir = self._ensure_sink_dir()
        return {
            "calls": dict(self._calls),
            "ns": dict(self._ns),
            "changed": dict(self._changed),
            "errors": dict(self._errors),
            "owner_pid": self._owner_pid,
            "sink_dir": sink_dir,
            "sink_cleanup_registered": self._sink_cleanup_registered,
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._owner_pid = int(state.get("owner_pid", os.getpid()))
        self._sink_dir = state.get("sink_dir")
        self._sink_cleanup_registered = bool(
            state.get("sink_cleanup_registered", False)
        )
        if os.getpid() == self._owner_pid:
            self._calls = dict(state.get("calls") or {})
            self._ns = dict(state.get("ns") or {})
            self._changed = dict(state.get("changed") or {})
            self._errors = dict(state.get("errors") or {})
            return
        # Worker replica: record only deltas produced in this process and
        # flush them to the owner's sink when the worker exits.
        self._calls = {}
        self._ns = {}
        self._changed = {}
        self._errors = {}
        if self._sink_dir:
            atexit.register(self._flush_to_sink)

    def _flush_to_sink(self) -> None:
        if not self._sink_dir or not self._calls:
            return
        if os.getpid() == self._owner_pid:
            return
        entries = [
            [
                plugin_id,
                stage,
                self._calls[key],
                self._ns.get(key, 0),
                self._changed.get(key, 0),
                self._errors.get(key, 0),
            ]
            for key in sorted(self._calls)
            for plugin_id, stage in (key,)
        ]
        sink = Path(self._sink_dir)
        try:
            sink.mkdir(parents=True, exist_ok=True)
            target = sink / f"{os.getpid()}-{uuid.uuid4().hex}.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"entries": entries}, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        except OSError as exc:
            _LOGGER.debug(
                "plugin_telemetry_sink_write_failed sink=%s error=%s",
                self._sink_dir,
                str(exc),
            )

    def _merge_worker_sinks(self) -> None:
        if not self._sink_dir or os.getpid() != self._owner_pid:
            return
        sink = Path(self._sink_dir)
        if not sink.is_dir():
            return
        for path in sorted(sink.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                entries = payload.get("entries") if isinstance(payload, dict) else None
                if not isinstance(entries, list):
                    raise ValueError("malformed telemetry sink payload")
                for entry in entries:
                    plugin_id, stage, calls, ns, changed, errors = entry
                    if not isinstance(plugin_id, str) or not isinstance(stage, str):
                        continue
                    key = self._key(plugin_id, stage)
                    self._calls[key] = self._calls.get(key, 0) + int(calls)
                    self._ns[key] = self._ns.get(key, 0) + int(ns)
                    if int(changed):
                        self._changed[key] = self._changed.get(key, 0) + int(changed)
                    if int(errors):
                        self._errors[key] = self._errors.get(key, 0) + int(errors)
                path.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError) as exc:
                _LOGGER.debug(
                    "plugin_telemetry_sink_read_failed path=%s error=%s",
                    str(path),
                    str(exc),
                )

    def snapshot(self) -> dict[str, Any]:
        """Deterministic stats payload for run_artifacts / review.md."""
        self._merge_worker_sinks()
        plugins: dict[str, dict[str, int]] = {}
        stages: dict[str, dict[str, dict[str, int]]] = {}
        for key in sorted(self._calls):
            plugin_id, stage = key
            calls = self._calls[key]
            total_ns = self._ns.get(key, 0)
            changed = self._changed.get(key, 0)
            errors = self._errors.get(key, 0)
            entry = plugins.setdefault(
                plugin_id,
                {"calls": 0, "total_ns": 0, "changed": 0, "errors": 0},
            )
            entry["calls"] += calls
            entry["total_ns"] += total_ns
            entry["changed"] += changed
            entry["errors"] += errors
            stages.setdefault(plugin_id, {})[stage] = {
                "calls": calls,
                "total_ns": total_ns,
                "changed": changed,
                "errors": errors,
                "avg_ns": int(total_ns / calls) if calls else 0,
            }
        for entry in plugins.values():
            entry["avg_ns"] = (
                int(entry["total_ns"] / entry["calls"]) if entry["calls"] else 0
            )
        return {
            "schema_version": "plugin-telemetry.v1",
            "plugins": plugins,
            "stages": stages,
        }

    def __bool__(self) -> bool:
        return bool(self._calls)
