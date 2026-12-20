"""batho/modules/storage/arrow_bundle/paths — canonical repo-layout resolution.

Single read-only source of truth for artifact-derived paths (artifact dir,
agent dir, residuals, review, BSG store, lock file). Resolution never
creates directories; writers create the layout explicitly via
``BathoBundleManager.create_layout()`` / ``ensure_agent_layout()``.
"""

from __future__ import annotations

from pathlib import Path

from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

LOGGER = get_logger(__name__, component="arrow_bundle_paths")

BATHO_DIRNAME = ".batho"
ARTIFACT_DIRNAME = "artifact"
AGENT_DIRNAME = "agent"
DECISIONS_DIRNAME = "decisions"
PLUGINS_DIRNAME = "plugins"
JOURNAL_FILENAME = "journal.jsonl"
REVIEW_DIRNAME = "review"
REPORT_DIRNAME = "report"
BSG_DIRNAME = "bsg"
BSG_CURRENT_DIRNAME = "current"
LOCK_FILENAME = "batho.lock"
PLUGIN_SUFFIXES: tuple[str, ...] = (".yaml", ".yml")


def _configured_path(root_path: Path, key: str) -> Path | None:
    try:
        from batho.core.config import get_config_for_root

        cfg = get_config_for_root(root_path)
        raw = (cfg.get("paths") or {}).get(key)
        if not raw:
            return None
        path = Path(raw)
        if not path.is_absolute():
            path = root_path / path
        resolved = path.resolve()
        try:
            resolved.relative_to(root_path)
        except ValueError as exc:
            raise PathSecurityError(
                f"Unsafe {key} configured: {raw}"
            ) from exc
        return resolved
    except PathSecurityError:
        raise
    except Exception as exc:
        LOGGER.warning(
            "path_config_resolution_failed",
            root=str(root_path),
            path_key=key,
            error=str(exc),
        )
        return None


def resolve_bundle_dir(root: Path | str) -> Path:
    """Return the artifact dir for repo root from config or .batho/artifact/."""
    root_path = Path(root).resolve()
    configured = _configured_path(root_path, "artifact_dir")
    if configured is not None:
        return configured
    return root_path / BATHO_DIRNAME / ARTIFACT_DIRNAME


def bsg_dir(root: Path | str) -> Path:
    """Return the BSG store root for repo root from config or .batho/bsg/."""
    root_path = Path(root).resolve()
    configured = _configured_path(root_path, "bsg_dir")
    if configured is not None:
        return configured
    return root_path / BATHO_DIRNAME / BSG_DIRNAME


def bsg_current_dir(root: Path | str) -> Path:
    """Return the active ``current`` directory inside the BSG store."""
    return bsg_dir(root) / BSG_CURRENT_DIRNAME


def agent_dir(root: Path | str) -> Path:
    """The agent layer directory — sibling of the artifact dir."""
    return resolve_bundle_dir(root).parent / AGENT_DIRNAME


def decisions_dir(root: Path | str) -> Path:
    return agent_dir(root) / DECISIONS_DIRNAME


def plugins_dir(root: Path | str) -> Path:
    return agent_dir(root) / PLUGINS_DIRNAME


def journal_path(root: Path | str) -> Path:
    return agent_dir(root) / JOURNAL_FILENAME


def review_dir(root: Path | str) -> Path:
    return resolve_bundle_dir(root).parent / REVIEW_DIRNAME


def report_dir(root: Path | str) -> Path:
    return resolve_bundle_dir(root).parent / REPORT_DIRNAME


def batho_lock_path(root: Path | str) -> Path:
    """Cross-process lock file shared with the orchestrator build/patch lock."""
    root_path = Path(root).resolve()
    return root_path / BATHO_DIRNAME / LOCK_FILENAME


def default_mcp_registry_path() -> Path:
    return Path.home() / BATHO_DIRNAME / "mcp-repos.json"


def default_session_store_path() -> Path:
    return Path.home() / BATHO_DIRNAME / "mcp-sessions.db"


def plugin_files(root: Path | str) -> list[Path]:
    """Deterministically list candidate plugin files (*.yaml and *.yml)."""
    directory = plugins_dir(root)
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for suffix in PLUGIN_SUFFIXES:
        files.extend(directory.glob(f"*{suffix}"))
    return sorted((p for p in files if p.is_file()), key=lambda p: p.name)
