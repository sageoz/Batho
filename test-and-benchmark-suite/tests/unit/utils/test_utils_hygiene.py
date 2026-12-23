"""tests/utils/test_arch_core_011_hygiene.py — ARCH-CORE-011.

Minor hygiene: immutable encoding fallback constant, current module docstrings,
logged CLI output config fallback, and no legacy typing aliases in owned utils.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest
from structlog.testing import capture_logs

from batho.utils import cli_output, encoding
from batho.utils import hash as hash_utils

UTILS_DIR = REPO_ROOT / "batho" / "utils"
LEGACY_TYPING_NAMES = frozenset({"Optional", "Union", "Dict", "List", "Tuple", "Set"})


def test_fallback_encodings_is_immutable_and_decodes() -> None:
    assert isinstance(encoding.FALLBACK_ENCODINGS, tuple)
    assert encoding.decode_bytes_with_fallback("héllo".encode("latin-1")) == "héllo"


def test_stale_docstring_titles_fixed() -> None:
    assert encoding.__doc__.lstrip().startswith("batho/utils/encoding.py")
    assert hash_utils.__doc__.lstrip().startswith("batho/utils/hash.py")


def test_cli_output_config_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(*args, **kwargs):
        raise RuntimeError("config unavailable")

    monkeypatch.setattr("batho.core.config.get_config_cached", _fail)
    output = cli_output.CLIOutput()
    with capture_logs() as logs:
        engine = output._get_progress_engine()
    assert any(entry.get("event") == "progress_config_load_failed" for entry in logs)
    assert engine is not None


def _legacy_typing_violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "typing":
            for alias in node.names:
                if alias.name in LEGACY_TYPING_NAMES:
                    violations.append(
                        f"{path.name}:{node.lineno}: from typing import {alias.name}"
                    )
        elif isinstance(node, ast.Name) and node.id in LEGACY_TYPING_NAMES:
            violations.append(f"{path.name}:{node.lineno}: {node.id}")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "typing" and node.attr in LEGACY_TYPING_NAMES:
                violations.append(f"{path.name}:{node.lineno}: typing.{node.attr}")
    return violations


def test_no_legacy_typing_in_owned_utils() -> None:
    paths = sorted(UTILS_DIR.glob("*.py")) + [
        UTILS_DIR.parent / "core" / "config" / "__init__.py",
        UTILS_DIR.parent / "core" / "config" / "loader.py",
    ]
    violations: list[str] = []
    for path in paths:
        violations.extend(_legacy_typing_violations(path))
    assert not violations, violations
