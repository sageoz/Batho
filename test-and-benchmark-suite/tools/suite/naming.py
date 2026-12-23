"""tools/suite/naming.py — behavioural naming lint rules for the suite.

Forbidden provenance tokens (spec §4.3) lifted in file/class/function names
and file-name lint checks used by the analyzer and verify commands.
"""

from __future__ import annotations

import re

# Forbidden in file, class, and function names (case-insensitive).
FORBIDDEN_TOKEN_RES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"arch_[a-z]+_\d{3}",
        r"(^|_)arch(_|$)",
        r"phase\d",
        r"review_round",
        r"_wave\d",
        r"wave\d+(_|$)",
        r"spec\d",
        r"(^|_)task_?\d",
        r"(^|_)t\d{2}(_|$)",
        r"_fixes$",
    )
)

GENERIC_FILE_NAMES = frozenset(
    {"test_misc.py", "test_utils.py", "test_miscellaneous.py"}
)
MAX_FILE_STEM_LEN = 80


def forbidden_tokens_in(name: str) -> list[str]:
    """Return all forbidden provenance tokens present in *name*."""
    hits: list[str] = []
    for pattern in FORBIDDEN_TOKEN_RES:
        hits.extend(m.group(0).lower() for m in pattern.finditer(name))
    return sorted(set(hits))


def violates_naming(file_name: str) -> list[str]:
    """Naming-lint violations for a test file name."""
    problems = forbidden_tokens_in(file_name)
    if file_name in GENERIC_FILE_NAMES:
        problems.append("generic-name")
    stem = (
        file_name[len("test_") : -len(".py")]
        if file_name.startswith("test_")
        else file_name
    )
    if len(stem) > MAX_FILE_STEM_LEN:
        problems.append("too-long")
    return sorted(set(problems))
