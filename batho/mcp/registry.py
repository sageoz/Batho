"""Batho MCP Repo Registry — JSON-based registry of repos for multi-repo MCP mode.

Manages ~/.batho/mcp-repos.json which maps repo names to filesystem paths.
The MCP server reads this registry to create one BathoBundleReader per repo.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from batho.mcp.timestamps import parse_timestamp_epoch
from batho.modules.storage.arrow_bundle.paths import (
    default_mcp_registry_path,
    resolve_bundle_dir,
)
from batho.utils.file_io import InterProcessLock
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.registry")

DEFAULT_CONFIG_PATH = default_mcp_registry_path()

REGISTRY_SCHEMA_VERSION = 4

_REGISTRY_LOCK_TIMEOUT_S = 30.0
_REGISTRY_LOCK_RETRY_S = 0.01

# Sentinel for save(): "preserve the document's existing default field".
_UNSET = object()

# Resolution-via labels for the default-repo ladder (SPEC_MCP_DEFAULT_REPO DR-1).
VIA_STICKY = "sticky"
VIA_SOLE_ARTIFACT = "sole_artifact"
VIA_MOST_RECENT = "most_recent"
VIA_NONE = "none"


@dataclass(frozen=True, slots=True)
class RepoEntry:
    """A single registered repository (v3 schema)."""

    name: str
    path: str
    watch: bool = False
    debounce_ms: int = 2000
    max_file_size_kb: int | None = None
    # Watcher-v2 knobs — None means "inherit from batho.yaml watch: section".
    watch_mode: str = "auto"  # auto | fs | off
    max_staleness_ms: int | None = None
    flush_threshold: int | None = None
    last_synced: str | None = None  # ISO 8601 timestamp
    sync_state: str = "idle"  # idle | pending | patching | error
    # Dashboard additions (v3 schema)
    id: str = ""  # uuid4 hex, generated on add
    mode: str = "local"  # local | github
    branch: str | None = None
    status: str = "not_indexed"  # not_indexed | indexing | ready | stale | error
    last_built_at: str | None = None  # ISO 8601 timestamp
    created_at: str = ""  # ISO 8601 timestamp

    @property
    def artifact_dir(self) -> Path:
        return resolve_bundle_dir(self.path)


class RepoRegistry:
    """Manages a JSON registry of Batho repos at ~/.batho/mcp-repos.json."""

    VALID_SYNC_STATES = {"idle", "pending", "patching", "error"}
    VALID_STATUSES = {"not_indexed", "indexing", "ready", "stale", "error"}
    VALID_MODES = {"local", "github"}
    VALID_WATCH_MODES = {"auto", "fs", "off"}

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self._lock = threading.RLock()
        self._doc_cache: (
            tuple[tuple[int, int, int], list[RepoEntry], str | None, bool] | None
        ) = None

    @contextmanager
    def _registry_file_lock(self):
        lock_path = Path(str(self.config_path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + _REGISTRY_LOCK_TIMEOUT_S
        while True:
            lock = InterProcessLock(lock_path)
            try:
                lock.__enter__()
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_REGISTRY_LOCK_RETRY_S)
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    @contextmanager
    def _locked(self):
        with self._lock:
            with self._registry_file_lock():
                yield

    @staticmethod
    def _clamp_debounce_ms(val: Any) -> int:
        try:
            val_int = int(val)
            return max(100, min(60000, val_int))
        except (ValueError, TypeError):
            return 2000

    @staticmethod
    def _clamp_optional_ms(val: Any, lo: int, hi: int) -> int | None:
        """Clamp an optional millisecond knob; None/invalid stays None (inherit)."""
        if val is None:
            return None
        try:
            return max(lo, min(hi, int(val)))
        except (ValueError, TypeError):
            return None

    def _load_doc(self) -> tuple[list[RepoEntry], str | None, bool]:
        """Load the registry document: (entries, sticky default name, migrated).

        The sticky default is a document-level field (v4). An unknown or
        dangling name degrades to None with a warning — never a load failure.
        """
        try:
            st = self.config_path.stat()
        except OSError:
            with self._lock:
                self._doc_cache = None
            return [], None, False
        signature = (st.st_mtime_ns, st.st_size, st.st_ino)
        with self._lock:
            cached = self._doc_cache
            if cached is not None and cached[0] == signature:
                return (
                    [copy.deepcopy(e) for e in cached[1]],
                    cached[2],
                    cached[3],
                )
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            LOGGER.warning(
                "registry_load_error", path=str(self.config_path), error=str(exc)
            )
            return [], None, False

        repos = data.get("repos", []) if isinstance(data, dict) else []
        default_name = data.get("default") if isinstance(data, dict) else None
        default_name = str(default_name) if default_name is not None else None
        entries: list[RepoEntry] = []
        migrated = False
        for r in repos:
            if not isinstance(r, dict) or "name" not in r or "path" not in r:
                continue
            name = str(r["name"])
            path = str(r["path"])
            watch = bool(r.get("watch", False))
            debounce_ms = self._clamp_debounce_ms(r.get("debounce_ms", 2000))
            max_file_size_kb = r.get("max_file_size_kb")
            if max_file_size_kb is not None:
                try:
                    max_file_size_kb = int(max_file_size_kb)
                except (ValueError, TypeError):
                    max_file_size_kb = None
            last_synced = (
                str(r["last_synced"]) if r.get("last_synced") is not None else None
            )
            sync_state = str(r.get("sync_state", "idle"))
            if sync_state not in self.VALID_SYNC_STATES:
                sync_state = "idle"

            watch_mode = str(r.get("watch_mode", "auto"))
            if watch_mode not in self.VALID_WATCH_MODES:
                watch_mode = "auto"
            max_staleness_ms = self._clamp_optional_ms(
                r.get("max_staleness_ms"), 5_000, 600_000
            )
            flush_threshold = self._clamp_optional_ms(
                r.get("flush_threshold"), 10, 100_000
            )

            # v3 fields — v2 entries are genuinely migrated, not just defaulted:
            # the dashboard keys/routes by `id`, so it must exist and persist.
            is_legacy = "id" not in r
            entry_id = str(r.get("id", ""))
            if not entry_id:
                entry_id = uuid.uuid4().hex
                migrated = True
            created_at = str(r.get("created_at", ""))
            if not created_at:
                created_at = datetime.now(timezone.utc).isoformat()
                migrated = True

            mode = str(r.get("mode", "local"))
            if mode not in self.VALID_MODES:
                mode = "local"
            branch = str(r["branch"]) if r.get("branch") is not None else None

            entry = RepoEntry(
                name=name,
                path=path,
                watch=watch,
                debounce_ms=debounce_ms,
                max_file_size_kb=max_file_size_kb,
                watch_mode=watch_mode,
                max_staleness_ms=max_staleness_ms,
                flush_threshold=flush_threshold,
                last_synced=last_synced,
                sync_state=sync_state,
                id=entry_id,
                mode=mode,
                branch=branch,
                created_at=created_at,
            )

            # Status: keep explicit v3 values; derive legacy entries from the
            # artifact on disk so pre-built repos show as "ready".
            if is_legacy:
                if entry.artifact_dir.exists():
                    entry = replace(
                        entry,
                        status="ready",
                        last_built_at=datetime.fromtimestamp(
                            entry.artifact_dir.stat().st_mtime,
                            tz=timezone.utc,
                        ).isoformat(),
                    )
                migrated = True
            else:
                status = str(r.get("status", "not_indexed"))
                entry = replace(
                    entry,
                    status=(status if status in self.VALID_STATUSES else "not_indexed"),
                    last_built_at=(
                        str(r["last_built_at"])
                        if r.get("last_built_at") is not None
                        else None
                    ),
                )
            entries.append(entry)

        # v4: a sticky default naming an unregistered repo degrades to None
        # (DS-1) — warned, never fatal; the next save() drops it.
        if default_name is not None and default_name not in {e.name for e in entries}:
            LOGGER.warning(
                "default_cleared", reason="unknown repo", default=default_name
            )
            default_name = None
        with self._lock:
            self._doc_cache = (
                signature,
                [copy.deepcopy(e) for e in entries],
                default_name,
                migrated,
            )
        return entries, default_name, migrated

    def load(self) -> list[RepoEntry]:
        """Load entries from the JSON config file (read-only; never writes)."""
        entries, _default_name, _migrated = self._load_doc()
        return entries

    def migrate(self) -> bool:
        """Persist legacy-schema normalization (ids/status/timestamps) once."""
        with self._locked():
            entries, default_name, migrated = self._load_doc()
            if not migrated:
                return False
            try:
                self._save_doc(entries, default_name)
            except OSError as exc:
                LOGGER.warning("registry_migration_save_failed", error=str(exc))
                raise
            LOGGER.info(
                "registry_migrated_v3",
                path=str(self.config_path),
                count=len(entries),
            )
            return True

    def _save_doc(self, entries: list[RepoEntry], default_name: str | None) -> None:
        """Write the registry document atomically. Creates parent dirs if needed."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": REGISTRY_SCHEMA_VERSION,
            "default": default_name,
            "repos": [asdict(e) for e in entries],
        }
        fd, tmp_path = tempfile.mkstemp(
            dir=self.config_path.parent, prefix="mcp-repos.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2))
            os.replace(tmp_path, str(self.config_path))
            with self._lock:
                self._doc_cache = None
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def save(self, entries: list[RepoEntry], default: Any = _UNSET) -> None:
        """Write entries atomically, preserving the sticky default unless given.

        ``default=_UNSET`` (the default) re-reads the document's current
        ``default`` field so mutators (add/update/remove) never wipe it; pass
        ``default=None`` explicitly to clear, or a name to set.
        """
        with self._locked():
            if default is _UNSET:
                default = self._load_doc()[1]
            self._save_doc(entries, default)

    def default_name(self) -> str | None:
        """The stored sticky default, validated against registered entries."""
        return self._load_doc()[1]

    def set_default(self, name: str) -> RepoEntry | None:
        """Pin the sticky default to a registered repo (DR-2). Returns the entry.

        Unknown names return None (caller renders the teaching error). The
        target is NOT required to have an artifact yet — pinning intent to
        build later is legitimate; the resolution ladder re-checks
        has_artifact at every resolution.
        """
        with self._locked():
            entries = self.load()
            target = next((e for e in entries if e.name == name), None)
            if target is None:
                return None
            self._save_doc(entries, name)
            LOGGER.info("registry_set_default", name=name)
            return target

    def resolve_default(self) -> tuple[RepoEntry | None, str]:
        """Artifact-aware default-repo ladder (SPEC_MCP_DEFAULT_REPO DR-1).

        L1 sticky default (if set AND the entry still has an artifact)
        L2 the ONLY registered entry with an artifact — regardless of order
        L3 most recent last_built_at (tie: last_synced, then name asc)
        L4/L5 (--root fallback / teaching error) live in tools.py — this
        returns (None, "none") when no registered entry has an artifact.

        Returns (entry, via) with via in {sticky, sole_artifact,
        most_recent, none}. Gate is has_artifact() (filesystem truth),
        re-checked per call; sync_state never gates (a patching repo stays
        readable — verified live).
        """
        entries, sticky, _ = self._load_doc()
        with_artifact = [e for e in entries if self.has_artifact(e)]
        if not with_artifact:
            return None, VIA_NONE
        if sticky is not None:
            sticky_entry = next((e for e in with_artifact if e.name == sticky), None)
            if sticky_entry is not None:
                return sticky_entry, VIA_STICKY
        if len(with_artifact) == 1:
            return with_artifact[0], VIA_SOLE_ARTIFACT
        # DR-3 deterministic tie-breaks: last_built_at desc → last_synced
        # desc → name asc. ISO timestamps parse to epoch (unparseable → 0.0).
        best = min(
            with_artifact,
            key=lambda e: (
                -parse_timestamp_epoch(e.last_built_at),
                -parse_timestamp_epoch(e.last_synced),
                e.name,
            ),
        )
        return best, VIA_MOST_RECENT

    def add(
        self,
        name: str,
        path: str,
        watch: bool = False,
        debounce_ms: int = 2000,
        max_file_size_kb: int | None = None,
        watch_mode: str = "auto",
        max_staleness_ms: int | None = None,
        flush_threshold: int | None = None,
    ) -> RepoEntry:
        """Add or update a repo entry. Returns the entry."""
        with self._locked():
            entries = self.load()
            resolved = str(Path(path).resolve())
            clamped_debounce = self._clamp_debounce_ms(debounce_ms)
            if watch_mode not in self.VALID_WATCH_MODES:
                watch_mode = "auto"
            existing = next((e for e in entries if e.name == name), None)
            if existing is not None:
                # Preserve stable identity + dashboard/watcher state across
                # upserts; only refresh the mutable path/watch knobs.
                entry = RepoEntry(
                    name=name,
                    path=resolved,
                    watch=watch,
                    debounce_ms=clamped_debounce,
                    max_file_size_kb=max_file_size_kb,
                    watch_mode=watch_mode,
                    max_staleness_ms=self._clamp_optional_ms(
                        max_staleness_ms, 5_000, 600_000
                    ),
                    flush_threshold=self._clamp_optional_ms(
                        flush_threshold, 10, 100_000
                    ),
                    last_synced=existing.last_synced,
                    sync_state=existing.sync_state,
                    id=existing.id or uuid.uuid4().hex,
                    mode=(
                        existing.mode if existing.mode in self.VALID_MODES else "local"
                    ),
                    branch=existing.branch,
                    status=(
                        existing.status
                        if existing.status in self.VALID_STATUSES
                        else "not_indexed"
                    ),
                    last_built_at=existing.last_built_at,
                    created_at=existing.created_at
                    or datetime.now(timezone.utc).isoformat(),
                )
                if entry.status == "not_indexed" and self.has_artifact(entry):
                    entry = replace(
                        entry,
                        status="ready",
                        last_built_at=datetime.fromtimestamp(
                            entry.artifact_dir.stat().st_mtime,
                            tz=timezone.utc,
                        ).isoformat(),
                    )
            else:
                entry = RepoEntry(
                    name=name,
                    path=resolved,
                    watch=watch,
                    debounce_ms=clamped_debounce,
                    max_file_size_kb=max_file_size_kb,
                    watch_mode=watch_mode,
                    max_staleness_ms=self._clamp_optional_ms(
                        max_staleness_ms, 5_000, 600_000
                    ),
                    flush_threshold=self._clamp_optional_ms(
                        flush_threshold, 10, 100_000
                    ),
                    id=uuid.uuid4().hex,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                # Reflect on-disk artifact state so pre-built repos do not briefly
                # misreport as not_indexed. Mirrors the v2→v3 migration logic.
                if self.has_artifact(entry):
                    entry = replace(
                        entry,
                        status="ready",
                        last_built_at=datetime.fromtimestamp(
                            entry.artifact_dir.stat().st_mtime,
                            tz=timezone.utc,
                        ).isoformat(),
                    )
            # Upsert: replace if name exists, otherwise append
            entries = [e for e in entries if e.name != name]
            entries.append(entry)
            self.save(entries)
            LOGGER.info(
                "registry_add",
                name=name,
                path=resolved,
                watch=watch,
                debounce_ms=clamped_debounce,
            )
            return entry

    def update_sync_state(
        self,
        name: str,
        sync_state: str,
        last_synced: str | None = None,
    ) -> RepoEntry | None:
        """Update only the sync state and last_synced fields for a repo entry."""
        if sync_state not in self.VALID_SYNC_STATES:
            sync_state = "idle"
        with self._locked():
            entries = self.load()
            target_entry: RepoEntry | None = None
            for idx, e in enumerate(entries):
                if e.name == name:
                    updates: dict[str, Any] = {"sync_state": sync_state}
                    if last_synced is not None:
                        updates["last_synced"] = last_synced
                    target_entry = replace(e, **updates)
                    entries[idx] = target_entry
                    break
            if target_entry:
                self.save(entries)
                LOGGER.debug(
                    "registry_update_sync_state",
                    name=name,
                    sync_state=sync_state,
                    last_synced=last_synced,
                )
            return target_entry

    def remove(self, name: str) -> bool:
        """Remove a repo entry by name. Returns True if removed, False if not found.

        Clears the sticky default when it pointed at the removed repo (DR-8);
        the next resolution falls through the ladder.
        """
        with self._locked():
            entries, default_name, _ = self._load_doc()
            filtered = [e for e in entries if e.name != name]
            if len(filtered) == len(entries):
                return False
            new_default = default_name if default_name != name else None
            if new_default != default_name:
                LOGGER.info("default_cleared", reason="repo removed", default=name)
            self._save_doc(filtered, new_default)
            LOGGER.info("registry_remove", name=name)
            return True

    def get(self, name: str) -> RepoEntry | None:
        """Look up a repo entry by name."""
        for entry in self.load():
            if entry.name == name:
                return entry
        return None

    def get_by_id(self, entry_id: str) -> RepoEntry | None:
        """Look up a repo entry by uuid (v3 `id` field)."""
        for entry in self.load():
            if entry.id == entry_id:
                return entry
        return None

    def update_status(
        self,
        name: str,
        status: str,
        last_built_at: str | None = None,
    ) -> RepoEntry | None:
        """Update the dashboard build status (and optionally last_built_at) for a repo."""
        if status not in self.VALID_STATUSES:
            status = "error"
        with self._locked():
            entries = self.load()
            target_entry: RepoEntry | None = None
            for idx, e in enumerate(entries):
                if e.name == name:
                    updates: dict[str, Any] = {"status": status}
                    if last_built_at is not None:
                        updates["last_built_at"] = last_built_at
                    target_entry = replace(e, **updates)
                    entries[idx] = target_entry
                    break
            if target_entry:
                self.save(entries)
                LOGGER.debug(
                    "registry_update_status",
                    name=name,
                    status=status,
                    last_built_at=last_built_at,
                )
            return target_entry

    def list_all(self) -> list[RepoEntry]:
        """Return all registered repo entries."""
        return self.load()

    @staticmethod
    def has_artifact(entry: RepoEntry) -> bool:
        """Check if the repo has a resolved artifact directory."""
        return entry.artifact_dir.exists()
