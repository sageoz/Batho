"""batho_plugin/packs.py — generic YAML data-pack loader.

Converts declarative pack YAML into DataPlugin instances (T07/T08). Pack
schema::

    plugin_id: lang-python          # required, unique
    version: "1.0.0"                # required
    class: core                     # core | standard | experimental
    language: python                # optional — scopes data per-language
    requires: [batho_plugin.core]   # optional dependency declarations
    data:
      sets:                         # name → list[str] → frozenset
        builtins: [int, str, ...]
      maps:                         # name → arbitrary JSON-safe value
        comment_syntax:
          line: ["#"]
          block: [["\"", "\""]]

When ``language`` is set, the compiled data is language-scoped
(``per_language[language]``) — the host's override-with-fallback lookup then
returns the pack's data only for that language (a Python file must be pruned
by Python's builtins only). Policy packs (no ``language`` key) compile to
top-level data. Unknown top-level/data keys are rejected at load (T07 gate).
"""

from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import yaml
from batho_plugin.api import DataPlugin, PluginData

# stdlib logging — packs.py is SDK surface, not a Tier-3 engine-coupled
# module: no batho.* imports may appear here (the SDK has no engine
# dependency; rule_engine.py is the documented exception).
_LOGGER = logging.getLogger(__name__)

_ALLOWED_TOP_KEYS = frozenset(
    {
        "plugin_id",
        "version",
        "class",
        "language",
        "data",
        "requires",
    }
)
_DATA_KEYS = frozenset({"sets", "maps", "per_language"})
_VALID_CLASSES = frozenset({"core", "standard", "experimental"})
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_UNSET = object()


def _load_yaml_document(text: str) -> Any:
    return yaml.load(text, Loader=_YAML_LOADER)


class PackValidationError(ValueError):
    """Raised when a pack YAML file is structurally invalid."""


def _compile_data_section(raw: Any, where: str) -> PluginData:
    if raw is None:
        return PluginData()
    if not isinstance(raw, dict):
        raise PackValidationError(f"{where}: 'data' must be a mapping")
    unknown = set(raw) - _DATA_KEYS
    if unknown:
        raise PackValidationError(f"{where}: unknown data keys {sorted(unknown)}")
    if "per_language" in raw:
        raise PackValidationError(
            f"{where}: per_language is derived from the 'language' key, "
            "not declared in pack YAML"
        )

    sets: dict[str, frozenset[str]] = {}
    for name, entries in (raw.get("sets") or {}).items():
        if not isinstance(entries, list) or not all(
            isinstance(x, str) for x in entries
        ):
            raise PackValidationError(f"{where}: sets.{name} must be a list of strings")
        sets[str(name)] = frozenset(entries)

    maps: dict[str, Any] = {}
    for name, value in (raw.get("maps") or {}).items():
        maps[str(name)] = value

    return PluginData(sets=sets, maps=maps)


class YamlDataPlugin:
    """A YAML-defined :class:`DataPlugin` (core-pack data file)."""

    def __init__(self, path: Path, *, raw: Any = _UNSET) -> None:
        self.path = path
        if raw is _UNSET:
            raw = _load_yaml_document(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise PackValidationError(f"{path}: top level must be a mapping")
        unknown = set(raw) - _ALLOWED_TOP_KEYS
        if unknown:
            raise PackValidationError(
                f"{path}: unknown top-level keys {sorted(unknown)}"
            )

        plugin_id = raw.get("plugin_id")
        version = raw.get("version")
        if not plugin_id or not isinstance(plugin_id, str):
            raise PackValidationError(f"{path}: 'plugin_id' must be a non-empty string")
        if not version or not isinstance(version, str):
            raise PackValidationError(f"{path}: 'version' must be a non-empty string")
        pack_class = raw.get("class", "standard")
        if pack_class not in _VALID_CLASSES:
            raise PackValidationError(
                f"{path}: 'class' must be one of {sorted(_VALID_CLASSES)}"
            )
        language = raw.get("language")
        if language is not None and not isinstance(language, str):
            raise PackValidationError(f"{path}: 'language' must be a string")
        requires = raw.get("requires") or ()
        if not isinstance(requires, list) or not all(
            isinstance(r, str) for r in requires
        ):
            raise PackValidationError(f"{path}: 'requires' must be a list of strings")

        self.plugin_id: str = plugin_id
        self.version: str = str(version)
        self.pack_class: str = pack_class
        self.language: str | None = language
        self.requires: tuple[str, ...] = tuple(str(r) for r in requires)
        self._data = _compile_data_section(raw.get("data"), str(path))

    def compile(self) -> PluginData:
        if self.language:
            return PluginData(per_language={self.language: self._data})
        return self._data

    @classmethod
    def from_file(cls, path: Path | str) -> "YamlDataPlugin":
        return cls(Path(path))


def _is_rule_plugin_doc(doc: Any) -> bool:
    """True when a parsed YAML document is an executable rule plugin."""
    if not isinstance(doc, dict):
        return False
    schema_version = doc.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version.startswith(
        "bsg-plugin.v"
    ):
        return False
    rules = doc.get("rules")
    return (
        isinstance(rules, list)
        and len(rules) > 0
        and all(isinstance(rule, dict) for rule in rules)
    )


@lru_cache(maxsize=1024)
def _is_rule_plugin_file_for(path_str: str, mtime_ns: int, size: int) -> bool:
    """Stat-keyed cache for :func:`_is_rule_plugin_file` (discovery runs per rule load)."""
    return _is_rule_plugin_file_uncached(Path(path_str))


def _is_rule_plugin_file(path: Path) -> bool:
    """True when the YAML is an executable rule plugin, not a fixture/data pack.

    Rule plugins and data packs share the core directory tree (spec §16.3).
    A file counts as a rule plugin only when it parses to a mapping declaring
    ``schema_version: bsg-plugin.v*`` and carries a non-empty ``rules`` list of
    mappings. Fixture documents (``given``/``expect``) and ruleless stubs never
    enter runtime discovery.
    """
    try:
        st = path.stat()
    except OSError:
        return _is_rule_plugin_file_uncached(path)
    return _is_rule_plugin_file_for(str(path), st.st_mtime_ns, st.st_size)


def _is_rule_plugin_file_uncached(path: Path) -> bool:
    try:
        doc = _load_yaml_document(path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, yaml.YAMLError) as exc:
        _LOGGER.debug(
            "rule_plugin_probe_read_failed path=%s error=%s", str(path), str(exc)
        )
        return False
    return _is_rule_plugin_doc(doc)


def load_pack_dir(pack_dir: Path) -> list[DataPlugin]:
    """Load every data-pack ``*.yaml`` under *dir* (sorted, deterministic).

    Language packs live under ``language_packs/``; policy packs sit at the
    pack root; rule plugins (``schema_version: bsg-plugin.*``) are skipped —
    they load through the rule engine, not the pack loader. Missing
    directory → empty list (pack optional).
    """
    if not pack_dir.is_dir():
        return []
    data_plugins: list[DataPlugin] = []
    for path in sorted(pack_dir.rglob("*.yaml")):
        try:
            doc = _load_yaml_document(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            _LOGGER.debug("pack_doc_probe_failed path=%s error=%s", str(path), str(exc))
            # Preserve the historical failure mode (invalid data pack raises).
            data_plugins.append(YamlDataPlugin(path))
            continue
        if _is_rule_plugin_doc(doc):
            continue
        data_plugins.append(YamlDataPlugin(path, raw=doc))
    return data_plugins


@dataclass(frozen=True, slots=True)
class RulePackPlugin:
    """Adapter exposing a YAML rule plugin to ``PluginHost.register_rule()``."""

    plugin_id: str
    version: str
    rule_ids: tuple[str, ...]
    path: str  # informational — source file
    plugin_class: str = "standard"
    source_hash: str = ""


def _rule_pack_plugin_from_doc(
    path: Path, doc: dict[str, Any], raw_bytes: bytes
) -> RulePackPlugin:
    raw_rule_ids = tuple(
        str(rule.get("rule_id") or rule.get("name") or "")
        for rule in (doc.get("rules") or [])
        if isinstance(rule, dict)
    )
    return RulePackPlugin(
        plugin_id=str(doc.get("plugin_id") or path.stem),
        version=str(doc.get("version") or "0.0.0"),
        rule_ids=tuple(rule_id for rule_id in raw_rule_ids if rule_id),
        path=path.name,
        plugin_class=str(doc.get("class") or "standard"),
        source_hash=hashlib.sha256(raw_bytes).hexdigest(),
    )


def _rule_pack_plugin_from_file(path: Path) -> RulePackPlugin | None:
    try:
        raw_bytes = path.read_bytes()
        doc = _load_yaml_document(raw_bytes.decode("utf-8", errors="ignore")) or {}
    except Exception as exc:  # noqa: BLE001 — per-file discovery isolation
        _LOGGER.warning(
            "rule_pack_plugin_skipped_unreadable path=%s error=%s",
            str(path),
            str(exc),
        )
        return None
    if not isinstance(doc, dict):
        _LOGGER.warning("rule_pack_plugin_skipped_non_mapping path=%s", str(path))
        return None
    return _rule_pack_plugin_from_doc(path, doc, raw_bytes)


def build_rule_pack_plugins(paths: Iterable[Path]) -> list[RulePackPlugin]:
    """Build rule-pack adapters for *paths* in deterministic order."""
    plugins: list[RulePackPlugin] = []
    for path in sorted(set(paths), key=lambda item: item.as_posix()):
        plugin = _rule_pack_plugin_from_file(path)
        if plugin is not None:
            plugins.append(plugin)
    return plugins


def load_rule_pack_plugins(pack_dir: Path) -> list[RulePackPlugin]:
    """Load every rule-plugin YAML under *pack_dir* as a fingerprint-visible
    adapter (parallel to :func:`load_pack_dir` for data packs)."""
    if not pack_dir.is_dir():
        return []
    paths: list[Path] = []
    for ext in ("*.yaml", "*.yml"):
        paths.extend(pack_dir.rglob(ext))
    plugins: list[RulePackPlugin] = []
    for path in sorted(set(paths), key=lambda item: item.as_posix()):
        try:
            raw_bytes = path.read_bytes()
            doc = _load_yaml_document(raw_bytes.decode("utf-8", errors="ignore"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            _LOGGER.debug(
                "rule_pack_plugin_probe_failed path=%s error=%s",
                str(path),
                str(exc),
            )
            continue
        if not _is_rule_plugin_doc(doc):
            continue
        plugins.append(_rule_pack_plugin_from_doc(path, doc, raw_bytes))
    return plugins
