"""tests/unit/utils/test_utils_progress_pipeline_progress_counts_skipped_candidates.py — behaviour-split from tests/unit/utils/test_utils_progress.py."""

from __future__ import annotations

import io

import sys

from unittest import mock

import pytest

from batho.utils.progress import ProgressEngine, ProgressGate, _env_no_progress
from tests.unit.utils.test_utils_progress import _bad_callback
from tests.unit.utils.test_utils_progress import make_engine

class FakeTty(io.StringIO):
    """In-memory stream that reports isatty() == True."""

    def isatty(self) -> bool:
        return True



@pytest.mark.unit
def test_pipeline_progress_counts_skipped_candidates(tmp_path):
    """Every discovered candidate ticks exactly once — including files that
    fail stat before extraction — so the count matches the discovered total
    (issue 5445bfa46077)."""
    from batho.modules.extraction import pipeline

    ok = tmp_path / "ok.py"
    ok.write_text("def f():\n    return 1\n")
    missing = tmp_path / "missing.py"  # never created — stat() raises

    calls = []
    results, errors, _audit = pipeline.extract_and_emit_parallel(
        [(ok, str(ok)), (missing, str(missing))],
        configured_max_file_size_kb=500,
        bsg_cfg={"parallel": {"enabled": False}, "cache": {"enabled": False}},
        progress_callback=calls.append,
    )
    assert len(results) == 1
    assert errors == 1
    assert calls == [1, 1]


@pytest.mark.unit
def test_pipeline_progress_fallback_never_exceeds_total(tmp_path, monkeypatch):
    """A pool dying mid-iteration must not double-tick files it already
    reported — the sequential fallback re-ticks only unreported work items
    (issue d0e5ee8650e2)."""
    import multiprocessing

    from batho.modules.extraction import pipeline

    candidates = []
    for i in range(3):
        p = tmp_path / f"f{i}.py"
        p.write_text(f"def f{i}():\n    return {i}\n")
        candidates.append((p, str(p)))

    class _ExplodingPool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def imap_unordered(self, fn, items, chunksize=1):
            # Report one candidate as consumed, then die mid-iteration.
            yield (items[0][1], None)
            raise RuntimeError("pool exploded")

    class _FakeCtx:
        def Pool(self, *args, **kwargs):
            return _ExplodingPool()

    monkeypatch.setattr(multiprocessing, "get_context", lambda *a, **k: _FakeCtx())

    calls = []
    results, errors, _audit = pipeline.extract_and_emit_parallel(
        candidates,
        configured_max_file_size_kb=500,
        bsg_cfg={"parallel": {"enabled": True}, "cache": {"enabled": False}},
        progress_callback=calls.append,
    )
    # The pool's reported outcome (None = failed candidate) is retained and
    # counted once; only the two unreported candidates are reprocessed.
    assert len(results) == 2
    assert errors == 1
    assert calls == [1, 1, 1]
