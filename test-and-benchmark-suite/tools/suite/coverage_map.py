"""tools/suite/coverage_map.py — coverage.json -> module/file metrics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from .contracts import (
    CoverageFileRow,
    CoveragePayload,
    ModuleCoverage,
)


def load_coverage(path: Path) -> CoveragePayload:
    if not path.exists():
        return {}
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return {}
    return cast(CoveragePayload, payload)


def module_coverage(
    coverage: CoveragePayload, source_globs: list[str]
) -> ModuleCoverage:
    """Aggregate coverage over files matching the module's source globs."""
    files = coverage.get("files", {})
    matched_statements = 0
    covered_statements = 0
    missing_lines = 0
    file_rows: list[CoverageFileRow] = []
    for file_path, data in sorted(files.items()):
        norm = file_path.replace("\\", "/")
        if not matches_any(norm, source_globs):
            continue
        summary = data.get("summary", {})
        statements = summary.get("num_statements", 0)
        covered = summary.get("covered_lines", 0)
        missing = summary.get("missing_lines", 0)
        matched_statements += statements
        covered_statements += covered
        missing_lines += missing
        pct = summary.get("percent_covered", 0.0)
        file_rows.append(
            {
                "file": norm,
                "statements": statements,
                "covered": covered,
                "missing": missing,
                "pct": round(pct, 1),
            }
        )
    line_pct = (
        round(100 * covered_statements / matched_statements, 1)
        if matched_statements
        else 0.0
    )
    return {
        "statements": matched_statements,
        "covered": covered_statements,
        "missing": missing_lines,
        "line_pct": line_pct,
        "files": file_rows,
    }


def matches_any(path: str, globs: list[str]) -> bool:
    for pattern in globs:
        if "**" in pattern:
            prefix = pattern.split("**")[0]
            if path.startswith(prefix):
                return True
        elif pattern.endswith("/*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern:
            return True
    return False


# Backwards-compatible private alias used by existing unit tests.
_matches_any = matches_any
