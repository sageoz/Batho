"""batho_plugin/rule_schema.py — JSON Schema boundary validation.

Validates raw plugin documents against the engine-owned
``bsg-plugin-schema-v2.json`` before normalization (fail-closed on unknown
schema versions, unknown keys and missing required fields), and exposes the
file/inline plugin validation entry points.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from pathlib import Path
from typing import Any

import yaml

from batho_plugin.rule_actions import _CaptureReferenceError
from batho_plugin.rule_compile import (
    _normalize_plugin_document,
    _rule_from_plugin_rule,
)
from batho_plugin.rule_conflicts import _detect_rule_conflicts
from batho_plugin.rule_models import (
    RuleDefinition,
    _RuleValidationError,
    _SCHEMA_VERSION,
)

_PLUGIN_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}
_PLUGIN_VALIDATORS: dict[str, Any] = {}
_PLUGIN_VALIDATOR_LOCK: threading.Lock = threading.Lock()


def _make_error_handler(
    stats: dict[str, Any],
    strict_validation: bool,
    logger: Any,
    event: str,
) -> Any:
    """Build the uniform validation-error handler used by loader/overrides."""

    def _handle_error(message: str) -> None:
        stats["errors"].append(message)
        if strict_validation:
            raise ValueError(message)
        logger.warning(event, error=message)

    return _handle_error


def _engine_compression_dir() -> Path:
    """Engine-owned schema JSONs stay in the ``batho`` package (spec §16.2 —
    the JSON Schemas are the engine's validation contract). Builtin rule
    YAMLs all moved to ``batho_plugin/core`` + ``batho_plugin/external``
    (T32); resolved lazily so the SDK never hardcodes paths."""
    import batho.modules.compression as _compression

    return Path(_compression.__file__).resolve().parent


def _schema_path() -> Path:
    return _engine_compression_dir() / "schemas" / "bsg-plugin-schema-v2.json"


def _schema_v1_path() -> Path:
    return _engine_compression_dir() / "schemas" / "bsg-plugin-schema-v1.json"


def _plugins_root() -> Path:
    """REMOVED (T32): builtin rule YAMLs no longer live in the engine —
    ``batho/modules/compression/plugins/`` was deleted after the §16.3
    relocation. Kept as a tombstone for introspection; nothing scans it."""
    return _engine_compression_dir() / "plugins"


def _get_plugin_validator(schema_version: str = _SCHEMA_VERSION) -> Any:
    """Return a cached JSON Schema validator for the plugin schema.

    Thread-safe: uses double-checked locking so the validator is built at most
    once per schema version even under concurrent BSG build calls.
    """

    if schema_version != _SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported plugin schema_version '{schema_version}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )

    validator = _PLUGIN_VALIDATORS.get(schema_version)
    if validator is not None:
        return validator

    with _PLUGIN_VALIDATOR_LOCK:
        validator = _PLUGIN_VALIDATORS.get(schema_version)
        if validator is not None:
            return validator

        try:
            from jsonschema import Draft202012Validator
        except Exception as exc:
            raise RuntimeError(
                "jsonschema is required for BSG plugin validation; "
                "install the 'jsonschema' package "
                f"({type(exc).__name__}: {exc})"
            ) from exc

        schema_file = _schema_path()
        try:
            schema_doc = json.loads(schema_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise RuntimeError(f"Failed to read plugin schema: {schema_file}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Invalid plugin schema JSON at {schema_file}: {exc}"
            ) from exc

        _PLUGIN_SCHEMA_CACHE[schema_version] = schema_doc
        validator = Draft202012Validator(schema_doc)
        _PLUGIN_VALIDATORS[schema_version] = validator
        return validator


def _detect_plugin_schema_version(raw_data: Any) -> str:
    """Best-effort schema version detection from a raw plugin YAML payload."""

    if isinstance(raw_data, dict):
        declared = raw_data.get("schema_version")
        if isinstance(declared, str) and declared.strip():
            return declared.strip()
    return _SCHEMA_VERSION


def _json_pointer(path_tokens: list[Any]) -> str:
    if not path_tokens:
        return "$"

    pointer = "$"
    for token in path_tokens:
        if isinstance(token, int):
            pointer = f"{pointer}[{token}]"
        else:
            pointer = f"{pointer}.{token}"
    return pointer


def _find_line_hint(source_text: str, pointer: str) -> int | None:
    if not source_text:
        return None

    if pointer == "$":
        return 1

    lines = source_text.splitlines()
    tokens = [token for token in pointer.replace("$.", "").split(".") if token]
    for token in reversed(tokens):
        if token.endswith("]") and "[" in token:
            token = token.split("[", 1)[0]
        if not token:
            continue
        marker = f"{token}:"
        for idx, line in enumerate(lines, start=1):
            if marker in line:
                return idx

    return None


def _validate_plugin_document(
    plugin_doc: Any,
    source_name: str,
    source_text: str,
    schema_version: str | None = None,
) -> None:
    if not isinstance(plugin_doc, dict):
        raise ValueError(
            f"{source_name}: plugin document must be a mapping "
            f"({_SCHEMA_VERSION})"
        )
    declared = plugin_doc.get("schema_version")
    target_version = schema_version or (
        declared if isinstance(declared, str) and declared.strip() else _SCHEMA_VERSION
    )
    if target_version != _SCHEMA_VERSION:
        raise ValueError(
            f"{source_name}: unsupported schema_version '{target_version}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )

    validator = _get_plugin_validator(target_version)
    errors = sorted(
        validator.iter_errors(plugin_doc),
        key=lambda item: (list(item.path), item.message),
    )
    if not errors:
        return

    first_error = errors[0]
    pointer = _json_pointer(list(first_error.path))
    line_hint = _find_line_hint(source_text, pointer)
    if line_hint is not None:
        raise ValueError(
            f"{source_name}: line {line_hint}: {first_error.message} ({pointer})"
        )
    raise ValueError(f"{source_name}: {first_error.message} ({pointer})")


def _load_plugin_document_raw(
    raw_data: Any,
    source_name: str,
    source_text: str,
    fallback_plugin_id: str,
    fallback_name: str,
) -> dict[str, Any]:
    """Validate raw v2 plugin YAML first, then canonicalize it."""
    if not isinstance(raw_data, dict):
        raise ValueError(
            f"{source_name}: plugin document must be a mapping "
            f"({_SCHEMA_VERSION})"
        )
    declared = raw_data.get("schema_version")
    if isinstance(declared, str) and declared.strip() and declared.strip() != _SCHEMA_VERSION:
        raise ValueError(
            f"{source_name}: unsupported schema_version '{declared.strip()}'. "
            f"Expected '{_SCHEMA_VERSION}'."
        )
    _validate_plugin_document(
        raw_data,
        source_name,
        source_text,
        schema_version=(declared.strip() if isinstance(declared, str) and declared.strip() else _SCHEMA_VERSION),
    )
    return _normalize_plugin_document(raw_data, fallback_plugin_id, fallback_name)


def validate_plugin_content(
    content: str | dict[str, Any],
    *,
    source_name: str = "<inline>",
    strict: bool = False,
) -> dict[str, Any]:
    """Validate inline plugin YAML text or a parsed dict against the BSG schema.

    Performs the same normalization, schema validation, rule compilation,
    structural checks, conflict detection, and strict-warning promotion as
    :func:`validate_plugin_file` without touching the filesystem.
    """

    result: dict[str, Any] = {
        "valid": False,
        "plugin_file": source_name,
        "schema_version": None,
        "rule_count": 0,
        "warnings": [],
        "errors": [],
        "conflict_warnings": [],
        "depends_on": [],
    }

    try:
        if isinstance(content, str):
            source_text = content
            raw_data = yaml.safe_load(source_text)
        elif isinstance(content, dict):
            source_text = ""
            raw_data = copy.deepcopy(content)
        else:
            raise ValueError("Plugin content must be YAML text or a mapping")

        plugin_stem = Path(source_name).stem or source_name
        if isinstance(raw_data, dict) and isinstance(raw_data.get("schema_version"), str):
            result["schema_version"] = raw_data.get("schema_version")
        plugin_doc = _load_plugin_document_raw(
            raw_data,
            source_name,
            source_text,
            plugin_stem,
            plugin_stem,
        )

        schema_version = str(plugin_doc.get("schema_version", _SCHEMA_VERSION))
        result["schema_version"] = schema_version
        result["depends_on"] = list(plugin_doc.get("depends_on", []) or [])

        rules = plugin_doc.get("rules", [])
        result["rule_count"] = len(rules) if isinstance(rules, list) else 0

        if not plugin_doc.get("enabled", True):
            result["warnings"].append("Plugin is marked as disabled")

        compiled_rules: list[RuleDefinition] = []
        seen_rule_ids: dict[str, int] = {}
        plugin_bidirectional = bool(plugin_doc.get("bidirectional", False))
        for idx, raw_rule in enumerate(rules if isinstance(rules, list) else []):
            try:
                compiled = _rule_from_plugin_rule(
                    plugin_stem,
                    raw_rule,
                    schema_version=schema_version,
                    plugin_bidirectional=plugin_bidirectional,
                )
                compiled_rules.append(compiled)
                if compiled.rule_id in seen_rule_ids:
                    result["warnings"].append(
                        f"duplicate rule_id '{compiled.rule_id}' "
                        f"at indexes {seen_rule_ids[compiled.rule_id]} and {idx}"
                    )
                else:
                    seen_rule_ids[compiled.rule_id] = idx
            except (_CaptureReferenceError, _RuleValidationError) as exc:
                result["errors"].append(f"Rule {idx}: {exc}")
            except Exception as exc:
                result["warnings"].append(f"Rule {idx}: {exc}")

        for compiled in compiled_rules:
            for rgx in compiled.match.regex_patterns:
                try:
                    re.compile(
                        rgx.pattern,
                        re.IGNORECASE if rgx.case_insensitive else 0,
                    )
                except re.error as exc:
                    result["warnings"].append(
                        f"rule '{compiled.name}' has invalid regex '{rgx.pattern}': {exc}"
                    )

            m = compiled.match
            if not (
                m.entity_types
                or m.name_patterns
                or m.file_patterns
                or m.content_patterns
                or m.regex_patterns
                or m.usn_tags_any
                or m.metadata_conditions
                or m.ast_edges_any
                or m.ast_edges_all
                or m.gap_entity_types
                or m.has_raw_content is not None
                or m.has_coverage_gap is not None
                or m.byte_range_start is not None
                or m.byte_range_end is not None
                or m.content_hash_pattern is not None
                or compiled.actions.derive_scope_tier
                or compiled.actions.derive_service_tag
            ):
                result["warnings"].append(
                    f"rule '{compiled.name}' has no matchers and no derive actions; "
                    "it will match every entity"
                )

        conflict_warnings = _detect_rule_conflicts(compiled_rules)
        result["conflict_warnings"] = conflict_warnings

        if strict and (result["warnings"] or conflict_warnings):
            for warning in result["warnings"]:
                result["errors"].append(warning)
            for conflict in conflict_warnings:
                result["errors"].append(
                    f"rule conflict: {conflict['rule_a']} <-> {conflict['rule_b']}: "
                    f"{conflict['overlap']}"
                )
            result["valid"] = not result["errors"]
        else:
            result["valid"] = not result["errors"]

    except yaml.YAMLError as exc:
        line_hint = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line_hint = int(mark.line) + 1
        if line_hint is not None:
            result["errors"].append(f"YAML parse error at line {line_hint}: {exc}")
        else:
            result["errors"].append(f"YAML parse error: {exc}")
    except ValueError as exc:
        result["errors"].append(str(exc))
    except Exception as exc:
        result["errors"].append(f"Validation failed: {exc}")

    return result


def validate_plugin_file(
    plugin_path: Path,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate a plugin YAML file against the BSG plugin schema.

    Args:
        plugin_path: Path to a plugin YAML file.
        strict: When True, promote structural warnings (unreachable rules,
            duplicate rule_ids, overlap hints) into errors.

    Returns a dict with validation results:
    - valid: bool
    - plugin_file: str
    - schema_version: str
    - rule_count: int
    - warnings: list[str]
    - errors: list[str]
    - conflict_warnings: list[dict]
    - depends_on: list[str]
    """

    result: dict[str, Any] = {
        "valid": False,
        "plugin_file": str(plugin_path),
        "schema_version": None,
        "rule_count": 0,
        "warnings": [],
        "errors": [],
        "conflict_warnings": [],
        "depends_on": [],
    }

    if not plugin_path.exists():
        result["errors"].append(f"File not found: {plugin_path}")
        return result

    try:
        source_text = plugin_path.read_text(encoding="utf-8")
    except ValueError as exc:
        result["errors"].append(str(exc))
        return result
    except Exception as exc:
        result["errors"].append(f"Validation failed: {exc}")
        return result

    result = validate_plugin_content(
        source_text,
        source_name=plugin_path.as_posix(),
        strict=strict,
    )
    result["plugin_file"] = str(plugin_path)
    return result
