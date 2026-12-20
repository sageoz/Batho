"""ARCH-EXTR-012 regression: pool fallback retains completed work.

A pool that dies mid-iteration must not discard results that were already
produced. The sequential fallback processes only candidates whose outcome
was not received from the pool, fires result/progress callbacks once per
file, and preserves deterministic sorted output.
"""

from __future__ import annotations

import multiprocessing
from pathlib import Path
from typing import Any

from batho.modules.extraction import pipeline


def _make_candidates(tmp_path: Path, count: int) -> list[tuple[Path, str]]:
    candidates: list[tuple[Path, str]] = []
    for index in range(count):
        path = tmp_path / f"mod_{index}.py"
        path.write_text(
            f"def fn_{index}(x):\n    return x + {index}\n", encoding="utf-8"
        )
        candidates.append((path, str(path)))
    return candidates


def test_arch_extr_012_fallback_does_not_reprocess_completed_items(
    tmp_path: Path, monkeypatch: Any
) -> None:
    candidates = _make_candidates(tmp_path, 3)
    real_worker = pipeline.process_file_single_pass_worker
    worker_calls: list[str] = []

    def _counting_worker(*args: Any, **kwargs: Any) -> Any:
        worker_calls.append(args[1])
        return real_worker(*args, **kwargs)

    monkeypatch.setattr(
        pipeline, "process_file_single_pass_worker", _counting_worker
    )

    class _ExplodingAfterOnePool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_ExplodingAfterOnePool":
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

        def imap_unordered(self, fn: Any, items: list[tuple], chunksize: int = 1):
            # First candidate completes in the pool, then the pool dies.
            yield fn(items[0])
            raise RuntimeError("pool worker crashed")

    class _FakeCtx:
        def Pool(self, *args: Any, **kwargs: Any) -> _ExplodingAfterOnePool:
            return _ExplodingAfterOnePool()

    monkeypatch.setattr(
        multiprocessing, "get_context", lambda *a, **k: _FakeCtx()
    )

    callback_results: list[Any] = []
    progress_calls: list[int] = []
    results, errors, _audit = pipeline.extract_and_emit_parallel(
        candidates,
        configured_max_file_size_kb=500,
        bsg_cfg={
            "parallel": {"enabled": True, "max_workers": 2},
            "cache": {"enabled": False},
        },
        result_callback=callback_results.append,
        progress_callback=progress_calls.append,
    )

    assert results, "fallback must retain resolved results"
    assert len(results) == len(candidates)
    assert errors == 0
    # Completed pool item must not be reprocessed by the fallback.
    assert len(worker_calls) == len(candidates)
    assert len(set(worker_calls)) == len(candidates)
    # Callback fires exactly once per candidate.
    callback_paths = [res[0] for res in callback_results if res is not None]
    assert len(callback_paths) == len(candidates)
    assert set(callback_paths) == {filepath for _path, filepath in candidates}
    assert progress_calls == [1, 1, 1]
    # Output stays deterministically sorted.
    assert [row[0] for row in results] == sorted(
        filepath for _path, filepath in candidates
    )


def test_arch_extr_012_completed_worker_failure_is_retained(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A completed pool outcome of ``None`` counts once and is not retried."""
    candidates = _make_candidates(tmp_path, 3)
    real_worker = pipeline.process_file_single_pass_worker
    worker_calls: list[str] = []

    def _counting_worker(*args: Any, **kwargs: Any) -> Any:
        worker_calls.append(args[1])
        return real_worker(*args, **kwargs)

    monkeypatch.setattr(
        pipeline, "process_file_single_pass_worker", _counting_worker
    )

    class _ExplodingAfterNonePool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_ExplodingAfterNonePool":
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

        def imap_unordered(self, fn: Any, items: list[tuple], chunksize: int = 1):
            yield (items[0][1], None)
            raise RuntimeError("pool worker crashed")

    class _FakeCtx:
        def Pool(self, *args: Any, **kwargs: Any) -> _ExplodingAfterNonePool:
            return _ExplodingAfterNonePool()

    monkeypatch.setattr(
        multiprocessing, "get_context", lambda *a, **k: _FakeCtx()
    )

    results, errors, _audit = pipeline.extract_and_emit_parallel(
        candidates,
        configured_max_file_size_kb=500,
        bsg_cfg={
            "parallel": {"enabled": True, "max_workers": 2},
            "cache": {"enabled": False},
        },
    )

    assert len(results) == len(candidates) - 1
    assert errors == 1
    # The None outcome was reported by the pool: only the other two
    # candidates are reprocessed by the fallback.
    assert len(worker_calls) == len(candidates) - 1
    assert set(worker_calls) == {filepath for _path, filepath in candidates[1:]}
