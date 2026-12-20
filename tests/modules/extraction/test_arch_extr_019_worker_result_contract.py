"""ARCH-EXTR-019 regression: typed worker result contract."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.modules.extraction import pipeline


def _run_small_worker(tmp_path: Path) -> Any:
    src = tmp_path / "sample.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    return pipeline.process_file_single_pass_worker(
        src,
        str(src),
        src.stat().st_mtime,
        src.stat().st_size,
        False,
        "",
        30,
        500,
        {"enabled": False},
        cache_variant=None,
        index_id="run-1",
        include_gaps=False,
        package=None,
        rules_config=None,
        root_path=None,
        ast_cache_dir=None,
    )


def test_arch_extr_019_worker_result_is_typed_named_tuple(tmp_path: Path) -> None:
    result = _run_small_worker(tmp_path)
    assert result is not None
    assert isinstance(result, pipeline.WorkerResult)
    assert isinstance(result, tuple)
    assert pipeline.WorkerResult._fields == (
        "filepath",
        "content_hash",
        "hollow_bytes",
        "rel_bytes",
        "agent_blob",
        "storage_blob",
        "global_manifest",
        "audit",
        "hits",
    )
    assert result.filepath == str(tmp_path / "sample.py")
    assert isinstance(result.content_hash, str)
    assert isinstance(result.hollow_bytes, bytes)
    assert isinstance(result.rel_bytes, bytes)
    assert isinstance(result.agent_blob, bytes)
    assert isinstance(result.storage_blob, bytes)
    assert isinstance(result.global_manifest, list)
    assert isinstance(result.audit, dict)
    assert isinstance(result.hits, dict)

    trimmed = pipeline._trim_result_blobs(result)
    assert isinstance(trimmed, pipeline.WorkerResult)
    assert trimmed.filepath == result.filepath
    assert trimmed.content_hash == result.content_hash
    assert trimmed.hollow_bytes == result.hollow_bytes
    assert trimmed.rel_bytes == result.rel_bytes
    assert trimmed.global_manifest == result.global_manifest
    assert trimmed.audit == result.audit
    assert trimmed.hits == result.hits
    assert trimmed.agent_blob is None
    assert trimmed.storage_blob is None


def test_arch_extr_019_serial_pipeline_accepts_typed_result(
    tmp_path: Path, monkeypatch: Any
) -> None:
    src = tmp_path / "sample.py"
    src.write_text("def g():\n    return 2\n", encoding="utf-8")
    seen: list[Any] = []

    results, errors, _audit = pipeline.extract_and_emit_parallel(
        [(src, str(src))],
        configured_max_file_size_kb=500,
        bsg_cfg={
            "parallel": {"enabled": False},
            "cache": {"enabled": False},
        },
        result_callback=seen.append,
    )
    assert errors == 0
    assert len(results) == 1
    assert len(seen) == 1
    assert isinstance(seen[0], pipeline.WorkerResult)
    # Streamed callback result carries heavy blobs; stored result is trimmed.
    assert isinstance(seen[0].agent_blob, bytes)
    assert results[0][4] is None
    assert results[0][5] is None
