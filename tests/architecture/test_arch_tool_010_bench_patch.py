"""ARCH-TOOL-010 regression: patch benchmark symmetry and fixture determinism."""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BENCH = _REPO_ROOT / "benchmarks" / "bench_patch.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location(
        "bench_patch_fidelity", _BENCH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_arch_tool_010_repeat_rewrite_is_deterministic_without_growth(
    tmp_path: Path,
) -> None:
    module = _load_bench()
    root = tmp_path / "repo"
    root.mkdir()
    files = module._make_repo(root, 6)
    originals = [path.read_text(encoding="utf-8") for path in files]

    rewrite = getattr(module, "_rewrite_changed_files")
    rewrite(files, originals, 2, 0)
    first_sizes = [path.stat().st_size for path in files[:2]]
    first_contents = [path.read_text(encoding="utf-8") for path in files[:2]]
    assert all(
        path.read_text(encoding="utf-8") == original
        for path, original in zip(files[2:], originals[2:])
    )

    rewrite(files, originals, 2, 1)
    second_contents = [path.read_text(encoding="utf-8") for path in files[:2]]
    second_sizes = [path.stat().st_size for path in files[:2]]

    # No cumulative growth; each repeat still changes the content.
    assert first_sizes == second_sizes
    assert first_contents != second_contents
    assert all(
        path.read_text(encoding="utf-8") == original
        for path, original in zip(files[2:], originals[2:])
    )
    # Same repeat index rewrites identical bytes deterministically.
    rewrite(files, originals, 2, 0)
    assert [path.read_text(encoding="utf-8") for path in files[:2]] == first_contents


def test_arch_tool_010_scan_timer_excludes_ignore_spec_load(
    tmp_path: Path, monkeypatch: Any
) -> None:
    module = _load_bench()
    import batho.modules.storage.arrow_bundle as bundle_pkg
    import batho.modules.storage.arrow_bundle.incremental as incremental_mod
    import batho.utils.ignore as ignore_mod

    class _FakeDb:
        def get_latest_run_id(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeEngine:
        def __init__(self, db: Any, base_run: Any) -> None:
            pass

        def scan_changes(self, **kwargs: Any) -> list[Any]:
            return []

    def _slow_load_spec(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.08)
        return None

    monkeypatch.setattr(bundle_pkg, "get_bundle", lambda root: _FakeDb())
    monkeypatch.setattr(incremental_mod, "IncrementalEngine", _FakeEngine)
    monkeypatch.setattr(ignore_mod, "load_ignore_spec", _slow_load_spec)

    elapsed_ms, count = module._time_scan(tmp_path)
    assert count == 0
    # The 80ms ignore-spec load happens outside the detect timer.
    assert elapsed_ms < 40.0, f"detect timer included ignore-spec load: {elapsed_ms:.1f}ms"


def test_arch_tool_010_change_count_mismatch_is_fatal() -> None:
    module = _load_bench()
    check = getattr(module, "_validate_change_count")
    check(10, 10)
    with pytest.raises(RuntimeError):
        check(10, 9)
    with pytest.raises(RuntimeError):
        check(0, 1)
