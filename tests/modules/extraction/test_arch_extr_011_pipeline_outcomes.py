"""ARCH-EXTR-011 regression tests: typed per-file extraction outcomes."""

from __future__ import annotations

from pathlib import Path

from batho.modules.extraction import pipeline
from batho.modules.extraction.pipeline import WorkerFailure, WorkerResult


def test_arch_extr_011_worker_failure_outcomes_are_typed(tmp_path: Path) -> None:
    ok_file = tmp_path / "ok.py"
    ok_file.write_text("def ok():\n    return 1\n")
    opaque_file = tmp_path / "unknown.xyz"
    opaque_file.write_text("hello\n")
    binary_file = tmp_path / "binary.bin"
    binary_file.write_bytes(b"\x00\x01\x02\x03")

    ok_result = pipeline.process_file_single_pass_worker(
        ok_file, str(ok_file), 1.0, ok_file.stat().st_size, False, None, 30, 500
    )
    assert isinstance(ok_result, WorkerResult)

    opaque_result = pipeline.process_file_single_pass_worker(
        opaque_file,
        str(opaque_file),
        1.0,
        opaque_file.stat().st_size,
        False,
        None,
        30,
        500,
    )
    assert isinstance(opaque_result, WorkerFailure)
    assert opaque_result.status == "opaque"

    binary_result = pipeline.process_file_single_pass_worker(
        binary_file,
        str(binary_file),
        1.0,
        binary_file.stat().st_size,
        False,
        None,
        30,
        500,
    )
    assert isinstance(binary_result, WorkerFailure)
    assert binary_result.status == "read_failed"


def test_arch_extr_011_error_count_counts_only_read_and_parse_failures(
    tmp_path: Path,
) -> None:
    (tmp_path / "ok.py").write_text("def ok():\n    return 1\n")
    (tmp_path / "poison.py").write_bytes(b"def \xff\xfe(:\n")
    (tmp_path / "unknown.xyz").write_text("hello\n")
    (tmp_path / "binary.bin").write_bytes(b"\x00\x01\x02\x03")
    candidates = [(p, str(p)) for p in sorted(tmp_path.iterdir())]

    results, error_count, audit = pipeline.extract_and_emit_parallel(
        candidates,
        500,
        {
            "parallel": {"enabled": False},
            "cache": {"enabled": False},
            "root_path": str(tmp_path),
        },
    )

    assert error_count == 1
    assert audit["outcome_counts"] == {
        "ok": 2,
        "opaque": 1,
        "read_failed": 1,
        "parse_failed": 0,
    }
    assert audit["opaque_count"] == 1
    assert audit["skipped_count"] == 1
    assert len(results) == 2


def test_arch_extr_011_parse_failure_is_isolated_and_reported(
    tmp_path: Path, monkeypatch
) -> None:
    good = tmp_path / "good.py"
    good.write_text("def good():\n    return 1\n")
    boom = tmp_path / "boom.py"
    boom.write_text("def boom():\n    return 2\n")

    from batho.modules.extraction.submodules.parser_factory.registry import (
        get_extractor_for_language,
    )

    extractor = get_extractor_for_language("python")
    assert extractor is not None
    original_parse = extractor.parse_file

    def _parse(filepath, *args, **kwargs):
        if filepath == str(boom):
            raise RuntimeError("poisoned file")
        return original_parse(filepath, *args, **kwargs)

    monkeypatch.setattr(extractor, "parse_file", _parse)

    callback_results: list[WorkerResult] = []
    results, error_count, audit = pipeline.extract_and_emit_parallel(
        [(good, str(good)), (boom, str(boom))],
        500,
        {
            "parallel": {"enabled": False},
            "cache": {"enabled": False},
            "root_path": str(tmp_path),
        },
        result_callback=callback_results.append,
    )
    assert len(results) == 1
    assert results[0][0] == str(good)
    assert error_count == 1
    assert audit["outcome_counts"]["parse_failed"] == 1
    assert len(callback_results) == 1

    failure = pipeline.process_file_single_pass_worker(
        boom, str(boom), 1.0, boom.stat().st_size, False, None, 30, 500
    )
    assert isinstance(failure, WorkerFailure)
    assert failure.status == "parse_failed"
    assert "poisoned file" in failure.error
