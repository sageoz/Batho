"""tools/suite/legacy/naming.py — migration-time name derivation helpers."""

from __future__ import annotations

import re

_FILLER_WORDS = frozenset({"regression", "fixes", "fix", "arch", "test", "tests", "merged", "wave"})

# Tokens stripped when deriving a behavioural subject. Order matters:
# longer/more specific patterns first.
_STRIP_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"arch_[a-z]+_merged(?:_\d{3})+",
        r"arch_[a-z]+(?:_\d{3})+",
        r"review_round\d+",
        r"review_fixes",
        r"phase\d+[a-z]?",
        r"wave\d+[a-z]?",
        r"spec\d+",
        r"task_?\d+",
        r"t\d{2}",
        r"merged",
    )
)


def _strip_tokens(text: str) -> str:
    out = text
    for pattern in _STRIP_PATTERNS:
        out = pattern.sub("_", out)
    return out


def clean_subject(text: str) -> str:
    """Derive a behaviour subject from a file stem or symbol name."""
    s = text
    if s.startswith("test_"):
        s = s[len("test_"):]
    s = _strip_tokens(s)
    words = [w for w in re.split(r"_+", s) if w and w not in _FILLER_WORDS]
    return "_".join(words)


def clean_symbol_name(name: str, *, is_class: bool = False) -> str:
    """Strip provenance tokens from a test function/class name."""
    if is_class:
        s = re.sub(r"Arch[A-Z][A-Za-z]*?\d{3}", "", name)
        s = re.sub(r"Phase\d+[a-z]?", "", s)
        s = re.sub(r"ReviewRound\d+", "", s)
        s = re.sub(r"Wave\d+[a-z]?", "", s)
        s = re.sub(r"Spec\d+", "", s)
        s = re.sub(r"(?<=[a-z])T\d{2}(?=[A-Z]|$)", "", s)
        if s in ("Test", ""):
            return name
        return s
    s = name
    prefix = "test_" if s.startswith("test_") else ""
    body = s[len(prefix):] if prefix else s
    body = _strip_tokens(body)
    words = [w for w in re.split(r"_+", body) if w and w not in _FILLER_WORDS]
    cleaned = "_".join(words)
    if not cleaned:
        return name
    return f"{prefix}{cleaned}"
