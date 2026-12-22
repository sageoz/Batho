"""tools/suite/llm_analysis.py — validation for the LLM-authored analysis artifact.

The LLM analysis artifact (``reports/suite/llm-analysis.json``, schema
``batho.suite.llm_analysis.v1``) is the single bridge between deterministic
suite data and non-deterministic agent analysis. It is written by an agent
(skill phase 2), never by a CLI command. Validation is strict: unknown keys
are rejected, required keys enforced, and the input digest is compared
against the suite-data digest so stale analysis is visibly flagged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LLM_ANALYSIS_SCHEMA = "batho.suite.llm_analysis.v1"

_TONES = frozenset({"info", "warning", "critical", "positive"})
_VERDICTS = frozenset({"flake", "real-regression", "noise", "inconclusive"})
_EFFORTS = frozenset({"S", "M", "L"})

_TOP_REQUIRED = frozenset({"schema", "generated_at", "agent", "executive_summary"})
_TOP_ALLOWED = frozenset(
    {
        "schema",
        "generated_at",
        "agent",
        "input_digest",
        "executive_summary",
        "sections",
        "triage",
        "future_scope",
        "deprecation_proposals",
    }
)
_SECTION_REQUIRED = frozenset({"id", "title", "narrative"})
_SECTION_ALLOWED = _SECTION_REQUIRED | frozenset({"tone", "evidence_refs"})
_TRIAGE_REQUIRED = frozenset({"subject", "verdict", "reasoning"})
_FUTURE_REQUIRED = frozenset({"title", "rationale"})
_FUTURE_ALLOWED = _FUTURE_REQUIRED | frozenset({"impact", "effort"})
_DEPRECATION_REQUIRED = frozenset({"target", "evidence"})


def _err(errors: list[str], path: str, message: str) -> None:
    errors.append(f"{path}: {message}")


def _check_keys(
    errors: list[str],
    obj: Any,
    path: str,
    required: frozenset[str],
    allowed: frozenset[str],
) -> bool:
    if not isinstance(obj, dict):
        _err(errors, path, "must be an object")
        return False
    for key in sorted(required - obj.keys()):
        _err(errors, path, f"missing required key '{key}'")
    unknown = set(obj.keys()) - allowed
    for key in sorted(unknown):
        _err(errors, path, f"unknown key '{key}'")
    return not unknown


def validate_llm_analysis(payload: Any) -> list[str]:
    """Return a list of validation errors; empty means valid."""
    errors: list[str] = []
    if not _check_keys(errors, payload, "$", _TOP_REQUIRED, _TOP_ALLOWED):
        if not isinstance(payload, dict):
            return errors
    if payload.get("schema") != LLM_ANALYSIS_SCHEMA:
        _err(
            errors,
            "$.schema",
            f"must be '{LLM_ANALYSIS_SCHEMA}', got {payload.get('schema')!r}",
        )
    for key in ("generated_at", "agent", "executive_summary"):
        if key in payload and not isinstance(payload[key], str):
            _err(errors, f"$.{key}", "must be a string")
    if "input_digest" in payload:
        if not isinstance(payload["input_digest"], str):
            _err(errors, "$.input_digest", "must be a string")
        elif not payload["input_digest"]:
            _err(errors, "$.input_digest", "must not be empty when present")

    sections = payload.get("sections", [])
    if not isinstance(sections, list):
        _err(errors, "$.sections", "must be a list")
    else:
        seen_ids: set[str] = set()
        for index, section in enumerate(sections):
            path = f"$.sections[{index}]"
            if not _check_keys(
                errors, section, path, _SECTION_REQUIRED, _SECTION_ALLOWED
            ):
                continue
            sid = section.get("id")
            if not isinstance(sid, str) or not sid:
                _err(errors, f"{path}.id", "must be a non-empty string")
            elif sid in seen_ids:
                _err(errors, f"{path}.id", f"duplicate section id '{sid}'")
            else:
                seen_ids.add(sid)
            for key in ("title", "narrative"):
                if not isinstance(section.get(key), str):
                    _err(errors, f"{path}.{key}", "must be a string")
            tone = section.get("tone", "info")
            if tone not in _TONES:
                _err(errors, f"{path}.tone", f"must be one of {sorted(_TONES)}")
            refs = section.get("evidence_refs", [])
            if not isinstance(refs, list) or not all(
                isinstance(r, str) for r in refs
            ):
                _err(errors, f"{path}.evidence_refs", "must be a list of strings")

    triage = payload.get("triage", [])
    if not isinstance(triage, list):
        _err(errors, "$.triage", "must be a list")
    else:
        for index, item in enumerate(triage):
            path = f"$.triage[{index}]"
            if not _check_keys(errors, item, path, _TRIAGE_REQUIRED, _TRIAGE_REQUIRED):
                continue
            if item.get("verdict") not in _VERDICTS:
                _err(
                    errors,
                    f"{path}.verdict",
                    f"must be one of {sorted(_VERDICTS)}",
                )

    future = payload.get("future_scope", [])
    if not isinstance(future, list):
        _err(errors, "$.future_scope", "must be a list")
    else:
        for index, item in enumerate(future):
            path = f"$.future_scope[{index}]"
            if not _check_keys(errors, item, path, _FUTURE_REQUIRED, _FUTURE_ALLOWED):
                continue
            if "effort" in item and item["effort"] not in _EFFORTS:
                _err(errors, f"{path}.effort", "must be one of ['L', 'M', 'S']")

    proposals = payload.get("deprecation_proposals", [])
    if not isinstance(proposals, list):
        _err(errors, "$.deprecation_proposals", "must be a list")
    else:
        allowed = _DEPRECATION_REQUIRED | frozenset({"risk"})
        for index, item in enumerate(proposals):
            path = f"$.deprecation_proposals[{index}]"
            _check_keys(errors, item, path, _DEPRECATION_REQUIRED, allowed)

    return errors


def load_llm_analysis(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Load and validate an LLM analysis artifact.

    Returns ``(payload, errors)`` — payload is None when the file is missing
    or unreadable; errors describe validation failures (empty when valid).
    """
    if not path.exists():
        return None, []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"unreadable or invalid JSON: {exc}"]
    return payload, validate_llm_analysis(payload)


def digest_status(payload: dict[str, Any], suite_digest: str) -> str:
    """Classify the artifact against the current suite-data digest.

    Returns one of ``current``, ``stale``, ``unknown`` (no digest recorded).
    """
    recorded = payload.get("input_digest")
    if not recorded:
        return "unknown"
    return "current" if recorded == suite_digest else "stale"
