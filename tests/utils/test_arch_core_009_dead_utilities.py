"""tests/utils/test_arch_core_009_dead_utilities.py — ARCH-CORE-009.

Dead utilities are deleted from the utils surface and hash imports/docstrings
are cleaned up.
"""

from __future__ import annotations

from pathlib import Path

from batho.utils import file_io, hash as hash_utils, ignore, path_sanitizer


def test_arch_core_009_rglob_ignored_filtered_removed() -> None:
    assert not hasattr(ignore, "rglob_ignored_filtered")
    assert hasattr(ignore, "walk_ignored_filtered")


def test_arch_core_009_read_file_text_removed() -> None:
    assert not hasattr(file_io, "read_file_text")


def test_arch_core_009_sanitize_diff_path_removed() -> None:
    assert not hasattr(path_sanitizer, "sanitize_diff_path")


def test_arch_core_009_validate_path_list_removed() -> None:
    assert not hasattr(path_sanitizer, "validate_path_list")


def test_arch_core_009_file_hash_cache_uses_mtime_argument(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / "sample.py"
    target.write_text("print('x')\n", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        hash_utils,
        "compute_file_hash",
        lambda filepath: calls.append(str(filepath)) or "digest",
    )
    hash_utils._compute_file_hash_cached_impl.cache_clear()
    try:
        assert hash_utils.compute_file_hash_cached(str(target), 1.0) == "digest"
        assert hash_utils.compute_file_hash_cached(str(target), 2.0) == "digest"
    finally:
        hash_utils._compute_file_hash_cached_impl.cache_clear()
    assert len(calls) == 2


def test_arch_core_009_hash_is_binary_public_and_docstring_current() -> None:
    assert callable(hash_utils.is_binary)
    assert hash_utils.is_binary(b"\x00\x01\x02")
    source = Path(hash_utils.__file__).read_text(encoding="utf-8")
    assert "backend/utils/hash.py" not in source
    assert "from datetime import datetime, timezone" not in source
    assert "from typing import Union" not in source
    assert "copied from file_io to avoid circular import" not in source
