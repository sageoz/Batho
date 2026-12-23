"""ARCH-TOOL-010 regression: patch benchmark symmetry and fixture determinism."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from tests.support.paths import BENCHMARKS_ROOT
from typing import Any

import pytest

_BENCH = BENCHMARKS_ROOT / "workloads/patch_fixed_cost.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_patch_fidelity", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_repeat_rewrite_is_deterministic_without_growth(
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


def test_scan_timer_excludes_ignore_spec_load(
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

    clock = {"now": 0.0}

    def _slow_load_spec(*args: Any, **kwargs: Any) -> Any:
        clock["now"] += 0.08
        return None

    monkeypatch.setattr(
        module,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"]),
    )
    monkeypatch.setattr(bundle_pkg, "get_bundle", lambda root: _FakeDb())
    monkeypatch.setattr(incremental_mod, "IncrementalEngine", _FakeEngine)
    monkeypatch.setattr(ignore_mod, "load_ignore_spec", _slow_load_spec)

    elapsed_ms, count = module._time_scan(tmp_path)
    assert count == 0
    # The 80ms ignore-spec load happens outside the detect timer.
    assert (
        elapsed_ms < 40.0
    ), f"detect timer included ignore-spec load: {elapsed_ms:.1f}ms"


def test_change_count_mismatch_is_fatal() -> None:
    module = _load_bench()
    check = getattr(module, "_validate_change_count")
    check(10, 10)
    with pytest.raises(RuntimeError):
        check(10, 9)
    with pytest.raises(RuntimeError):
        check(0, 1)


def test_runner_extracts_patch_fixed_cost_from_row_lists(tmp_path: Path) -> None:
    import json

    from benchmarks.cli import _extract_metrics

    out_path = tmp_path / "patch.json"
    out_path.write_text(
        json.dumps([
            {"files": 500, "fixed_cost_ms": 1307.5},
            {"files": 1000, "fixed_cost_ms": 2180.6},
        ]),
        encoding="utf-8",
    )
    metrics = _extract_metrics("patch_fixed_cost", "", out_path)
    assert metrics == {"fixed_cost_ms": 2180.6}
    out_path.write_text(json.dumps({"rows": [{"fixed_cost_ms": 999.0}]}), encoding="utf-8")
    assert _extract_metrics("patch_fixed_cost", "", out_path) == {"fixed_cost_ms": 999.0}
