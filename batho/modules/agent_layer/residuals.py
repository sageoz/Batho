"""batho/modules/agent_layer/residuals — tolerant residual registry reader + shared schema.

task-57 (ME-5): the residual registry lives in the agent layer
(``agent_dir(root)/residuals.json``) and is agent-written. The engine/MCP
side only reads it, so this module defines the shared wire schema
(``batho.refinement_residuals.v1``) and a tolerant, strictly read-only
reader. Absent, legacy, malformed, wrong-typed, or oversized files never
raise and never cause filesystem writes; the writer remains harness-owned.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from batho.modules.agent_layer import agent_dir

RESIDUALS_SCHEMA = "batho.refinement_residuals.v1"
RESIDUALS_FILENAME = "residuals.json"
MAX_RESIDUALS_BYTES = 1024 * 1024

RESIDUAL_KINDS: frozenset[str] = frozenset(
    {
        "gap",
        "apply-only-rule",
        "dead-rule",
        "not-split-worthy",
    }
)
RESIDUAL_OWNERSHIPS: frozenset[str] = frozenset(
    {
        "NeedsEngineChange",
        "NeedsData",
        "ManualReview",
    }
)
ENTRY_REQUIRED_FIELDS: tuple[str, ...] = (
    "kind",
    "ref",
    "reason",
    "ownership",
    "session",
)


def residuals_path(root: Path | str) -> Path:
    """Path to the residual registry for a repo root."""
    return agent_dir(root) / RESIDUALS_FILENAME


def _result(
    *,
    present: bool,
    schema: str | None,
    residuals: list[Any],
    warnings: list[str],
) -> dict[str, Any]:
    return {
        "present": present,
        "schema": schema,
        "residuals": residuals,
        "warnings": warnings,
    }


def _invalid(warnings: list[str]) -> dict[str, Any]:
    return _result(present=True, schema="invalid", residuals=[], warnings=warnings)


def _validate_entry(entry: Any, prefix: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(entry, dict):
        return [f"{prefix}: must be a JSON object"]
    for field in ENTRY_REQUIRED_FIELDS:
        if field not in entry:
            errors.append(f"{prefix}.{field}: required")
            continue
        value = entry[field]
        if not isinstance(value, str):
            errors.append(f"{prefix}.{field}: must be a string")
            continue
        if not value.strip():
            errors.append(f"{prefix}.{field}: must be a non-empty string")
            continue
        if field == "kind" and value not in RESIDUAL_KINDS:
            allowed = ", ".join(sorted(RESIDUAL_KINDS))
            errors.append(
                f"{prefix}.kind: unsupported value {value!r} (allowed: {allowed})"
            )
        if field == "ownership" and value not in RESIDUAL_OWNERSHIPS:
            allowed = ", ".join(sorted(RESIDUAL_OWNERSHIPS))
            errors.append(
                f"{prefix}.ownership: unsupported value {value!r} (allowed: {allowed})"
            )
    return errors


def validate_residuals_document(document: Any) -> list[str]:
    """Schema errors for a ``batho.refinement_residuals.v1`` document.

    Returns an empty list when valid. Pure read-only validation: no writes,
    no mutation of the input.
    """
    if not isinstance(document, dict):
        return ["document must be a JSON object"]

    errors: list[str] = []
    if "schema" not in document:
        errors.append("schema: required")
    else:
        schema = document["schema"]
        if not isinstance(schema, str):
            errors.append("schema: must be a string")
        elif schema != RESIDUALS_SCHEMA:
            errors.append(
                f"schema: unsupported schema {schema!r} (expected {RESIDUALS_SCHEMA!r})"
            )

    for field in ("updated_at", "session"):
        if field not in document:
            errors.append(f"{field}: required")
            continue
        value = document[field]
        if not isinstance(value, str):
            errors.append(f"{field}: must be a string")
        elif not value.strip():
            errors.append(f"{field}: must be a non-empty string")

    if "residuals" not in document:
        errors.append("residuals: required")
    else:
        residuals = document["residuals"]
        if not isinstance(residuals, list):
            errors.append("residuals: must be a list")
        else:
            for index, entry in enumerate(residuals):
                errors.extend(_validate_entry(entry, f"residuals[{index}]"))
    return errors


def _legacy_entries(
    entries: Any, label: str
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    if not isinstance(entries, list):
        return None, [f"{label}: 'residuals' must be a list"]
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None, [f"{label}: residuals[{index}] must be a JSON object"]
    return list(entries), []


def read_residuals(root: Path | str) -> dict[str, Any]:
    """Tolerant read of ``<root>/.batho/agent/residuals.json``.

    Always returns ``{present, schema, residuals, warnings}`` and never raises:

    - absent file: ``present=False``, ``schema=None``, no residuals/warnings;
    - legacy top-level list or unversioned ``{residuals: [...]}`` dict:
      ``schema="legacy"`` with a warning, entries preserved;
    - valid v1 document: ``schema=RESIDUALS_SCHEMA``;
    - malformed JSON, wrong types, oversized (> 1 MiB), or schema errors:
      ``schema="invalid"`` with warnings and no residuals.

    Strictly read-only: no files, directories, or caches are created or
    modified.
    """
    try:
        path = residuals_path(root)
        if not path.exists():
            return _result(present=False, schema=None, residuals=[], warnings=[])
        if not path.is_file():
            return _invalid([f"residuals path is not a file: {path}"])
        try:
            size = path.stat().st_size
        except OSError as exc:
            return _invalid([f"failed to stat residuals file: {exc}"])
        if size > MAX_RESIDUALS_BYTES:
            return _invalid(
                [
                    f"residuals file size {size} bytes exceeds 1 MiB cap "
                    f"({MAX_RESIDUALS_BYTES} bytes); refusing to read"
                ]
            )
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            return _invalid([f"failed to read residuals file: {exc}"])
        try:
            document = json.loads(text)
        except ValueError as exc:
            return _invalid([f"malformed residuals JSON: {exc}"])
    except Exception as exc:
        return _invalid([f"failed to read residuals file: {exc}"])

    if isinstance(document, list):
        entries, entry_warnings = _legacy_entries(document, "legacy residuals document")
        if entries is None:
            return _invalid(entry_warnings)
        return _result(
            present=True,
            schema="legacy",
            residuals=entries,
            warnings=[
                "legacy residuals document: top-level list without schema",
                *entry_warnings,
            ],
        )

    if not isinstance(document, dict):
        return _invalid(
            [
                f"residuals document must be a JSON object or list, got "
                f"{type(document).__name__}"
            ]
        )

    if "schema" not in document:
        if "residuals" not in document:
            return _invalid(["legacy residuals document: missing 'residuals' list"])
        entries, entry_warnings = _legacy_entries(
            document["residuals"], "legacy residuals document"
        )
        if entries is None:
            return _invalid(entry_warnings)
        return _result(
            present=True,
            schema="legacy",
            residuals=entries,
            warnings=[
                "legacy residuals document: missing schema; read as unversioned",
                *entry_warnings,
            ],
        )

    schema = document.get("schema")
    if not isinstance(schema, str):
        return _invalid(["schema: must be a string"])
    if schema != RESIDUALS_SCHEMA:
        return _invalid([f"unsupported residuals schema {schema!r}"])

    errors = validate_residuals_document(document)
    if errors:
        return _invalid([f"invalid residuals document: {error}" for error in errors])
    return _result(
        present=True,
        schema=RESIDUALS_SCHEMA,
        residuals=list(document["residuals"]),
        warnings=[],
    )
