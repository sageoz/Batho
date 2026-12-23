"""Behavioral coverage for batho.utils file_io, cli_output, ignore, logging, memory."""

from __future__ import annotations

import json
import logging as stdlib_logging
from pathlib import Path

import pytest

from batho.utils import cli_output as co
from batho.utils import file_io
from batho.utils import ignore as ignore_mod
from batho.utils import logging as log_mod
from batho.utils import memory_monitor as mm


def test_read_file_bytes_size_binary_and_missing(tmp_path: Path) -> None:
    text = tmp_path / "a.txt"
    text.write_text("héllo", encoding="utf-8")
    assert file_io.read_file_bytes(text, max_size_kb=100) == "héllo".encode("utf-8")
    assert (
        file_io.read_file_bytes(text, max_size_kb=100, normalize_encoding=False)
        is not None
    )
    assert file_io.read_file_bytes(text, max_size_kb=0) is None
    assert file_io.read_file_bytes(tmp_path / "missing.txt", max_size_kb=100) is None

    binary = tmp_path / "b.bin"
    binary.write_bytes(b"\x00\x01\x02\xff" * 10)
    assert file_io.read_file_bytes(binary, max_size_kb=100, detect_binary=True) is None


def test_write_atomically_variants_and_failures(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "out.txt"
    assert file_io.write_atomically(target, "hello") is True
    assert target.read_text() == "hello"

    json_target = tmp_path / "data.json"
    assert file_io.write_atomically(json_target, {"a": 1}, is_json=True) is True
    assert json.loads(json_target.read_text()) == {"a": 1}

    assert file_io.write_atomically(json_target, '{"b": 2}', is_json=True) is True
    assert json.loads(json_target.read_text()) == {"b": 2}

    bytes_target = tmp_path / "raw.bin"
    assert file_io.write_atomically(bytes_target, b"\x00\x01") is True
    assert bytes_target.read_bytes() == b"\x00\x01"

    # invalid JSON string → failure path returns False
    bad = tmp_path / "bad.json"
    assert file_io.write_atomically(bad, "not-json", is_json=True) is False
    assert not bad.exists()

    # ensure_parent=False with missing parent → failure path
    missing_parent = tmp_path / "no" / "dir" / "file.txt"
    assert file_io.write_atomically(missing_parent, "x", ensure_parent=False) is False


def test_inter_process_lock_acquire_release_and_queries(tmp_path: Path) -> None:
    lock_path = tmp_path / "repo.lock"
    lock = file_io.InterProcessLock(lock_path)
    with lock:
        assert lock.fd is not None
        assert file_io.InterProcessLock.is_held_by_current_process(lock_path) is True
        assert file_io.InterProcessLock.is_locked(lock_path) is True
        assert file_io.InterProcessLock.is_locked_by_other(lock_path) is False
        # reentrant acquisition by the same thread
        with lock:
            assert file_io.InterProcessLock.is_held_by_current_process(lock_path)
        assert file_io.InterProcessLock.is_held_by_current_process(lock_path) is True
    assert file_io.InterProcessLock.is_held_by_current_process(lock_path) is False
    assert file_io.InterProcessLock.is_locked_by_other(lock_path) is False

    # an unrelated lock file that doesn't exist reports not locked
    assert file_io.InterProcessLock.is_locked_by_other(tmp_path / "nope.lock") is False


def test_inter_process_lock_rejects_other_thread(tmp_path: Path) -> None:
    import threading

    lock_path = tmp_path / "thread.lock"
    lock = file_io.InterProcessLock(lock_path)
    errors: list[Exception] = []

    def _acquire() -> None:
        try:
            with lock:
                pass
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with lock:
        thread = threading.Thread(target=_acquire)
        thread.start()
        thread.join()
    assert errors and isinstance(errors[0], RuntimeError)


def test_cli_output_classify_and_emit(capsys: pytest.CaptureFixture[str]) -> None:
    out = co.CLIOutput(quiet=False, json_mode=False)
    assert out.classify("") == "info"
    assert out.classify("❌ failed") == "error"
    assert out.classify("error: bad") == "error"
    assert out.classify("⚠ careful") == "warning"
    assert out.classify("✅ done") == "success"
    assert out.classify("plain message") == "info"

    out.success("great", count=2)
    out.error("bad thing")
    out.warning("warn")
    out.info("info")
    out.json_response({"a": 1})
    out.write("❌ write error")
    out.write("✅ write ok")
    out.write("⚠ write warn")
    out.write("plain write")
    captured = capsys.readouterr()
    assert "great" in captured.out
    assert "bad thing" in captured.err
    assert "warn" in captured.err

    quiet = co.CLIOutput(quiet=True)
    quiet.info("suppressed")
    quiet.error("still shown")
    captured2 = capsys.readouterr()
    assert "suppressed" not in captured2.out
    assert "still shown" in captured2.err

    assert out._supports_color(None) is False


def test_cli_output_progress_indeterminate() -> None:
    out = co.CLIOutput()
    with out.progress_indeterminate("work") as handle:
        handle.update(1)


def test_ignore_helpers(tmp_path: Path) -> None:
    assert ignore_mod.load_default_patterns_from_yaml(tmp_path / "missing.yaml") == []
    patterns = ignore_mod.load_default_patterns_from_yaml()
    assert isinstance(patterns, list)

    (tmp_path / ".gitignore").write_text("*.log\n# comment\nbuild/\n", encoding="utf-8")
    spec = ignore_mod.load_ignore_spec(tmp_path, extra_patterns=["*.tmp"])
    assert ignore_mod.is_ignored(tmp_path / "app.log", tmp_path, spec) is True
    assert ignore_mod.is_ignored(tmp_path / "src" / "app.py", tmp_path, spec) is False

    # fnmatch fallback spec (list of patterns)
    fallback = ["*.log", "build/"]
    assert ignore_mod.is_ignored(tmp_path / "app.log", tmp_path, fallback) is True
    assert ignore_mod.is_ignored(tmp_path / "src" / "x.py", tmp_path, fallback) is False
    assert ignore_mod.is_ignored(tmp_path / "build", tmp_path, fallback) is True

    # path not under root and absolute → not ignored
    other = Path("/somewhere/else/app.log")
    assert ignore_mod.is_ignored(other, tmp_path, fallback) is False

    assert (
        ignore_mod.should_ignore_path(tmp_path / ".hidden" / "f.py", tmp_path, fallback)
        is True
    )
    assert (
        ignore_mod.should_ignore_path(tmp_path / "src" / "ok.py", tmp_path, fallback)
        is False
    )

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text("x", encoding="utf-8")
    (tmp_path / "app.log").write_text("x", encoding="utf-8")
    skipped: list[Path] = []
    walked = list(
        ignore_mod.walk_ignored_filtered(tmp_path, spec, skipped_paths=skipped)
    )
    assert walked
    assert any(path.name == "app.log" for path in skipped)


def test_logging_level_helpers() -> None:
    assert log_mod.get_log_level("debug") == stdlib_logging.DEBUG
    assert log_mod.get_log_level("nope") == stdlib_logging.INFO
    assert log_mod._coerce_log_level(10) == 10
    assert log_mod._coerce_log_level("warning") == stdlib_logging.WARNING
    assert log_mod._coerce_log_level(None) == stdlib_logging.INFO

    log_mod.configure_logging(stdlib_logging.DEBUG, json_format=True)
    log_mod.configure_logging({"level": "ERROR", "quiet": True, "format": "%(message)s"})
    log_mod.configure_logging(stdlib_logging.INFO, json_format=False, quiet=False)


def test_memory_monitor_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = mm.MemoryMonitor(
        warning_threshold_mb=1.0, critical_threshold_mb=2.0
    )
    stats = monitor.get_memory_stats()
    assert stats.rss_mb >= 0
    # cached second call returns same object
    assert monitor.get_memory_stats() is stats
    assert monitor.check_memory_usage("op") is not None

    quiet = mm.MemoryMonitor(
        warning_threshold_mb=1e9, critical_threshold_mb=1e9
    )
    assert quiet.check_memory_usage("op") is None

    assert mm.cap_workers_by_ram(1, 150.0) == 1
    assert mm.cap_workers_by_ram(8, 0) == 8
    assert mm.cap_workers_by_ram(8, 150.0) >= 1
    assert mm.get_rss_mb() >= 0
    assert mm.should_flush_for_memory(0) is False
    assert mm.should_flush_for_memory(1e12) is False

    with mm.memory_monitor("op", warning_threshold_mb=1e9, critical_threshold_mb=1e9):
        pass


def test_hash_binary_detection_and_file_hashes(tmp_path: Path) -> None:
    from batho.utils import hash as hash_mod

    assert hash_mod.is_binary(b"") is False
    assert hash_mod.is_binary(b"plain text content\n" * 5) is False
    assert hash_mod.is_binary(b"\x89PNG\r\n\x1a\n" + b"x" * 100) is True
    assert hash_mod.is_binary(b"\x00" * 200) is True
    assert hash_mod.is_binary(bytes(range(256)) * 16) is True

    assert len(hash_mod.compute_bytes_hash(b"abc")) == 64
    assert len(hash_mod.compute_bytes_hash(b"abc", truncate=8)) == 8
    assert len(hash_mod.compute_string_hash("abc")) == 64

    target = tmp_path / "h.txt"
    target.write_text("content", encoding="utf-8")
    digest = hash_mod.compute_file_hash(target)
    assert digest is not None and len(digest) == 64
    assert hash_mod.compute_file_hash(tmp_path / "missing") is None

    import os

    stat = target.stat()
    cached = hash_mod.compute_file_hash_cached(str(target), stat.st_mtime)
    assert cached == digest
    cached2 = hash_mod.compute_file_hash_cached(str(target), stat.st_mtime)
    assert cached2 == digest
    assert hash_mod.compute_file_hash_cached(str(tmp_path / "missing"), 0.0) is None


def test_logging_file_output_and_dict_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    log_mod.configure_logging(
        {"level": "INFO", "file": "logs/app.log", "json_format": True}
    )
    root = stdlib_logging.getLogger()
    file_handlers = [h for h in root.handlers if isinstance(h, stdlib_logging.FileHandler)]
    assert file_handlers, "expected a file handler"

    # unsafe path falls back to stderr-only without raising
    log_mod.configure_logging(stdlib_logging.INFO, file="/\x00/evil.log")
    log_mod.configure_logging_from_dict({"level": "DEBUG", "quiet": False})


def test_memory_monitor_critical_warning_and_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = mm.MemoryMonitor(warning_threshold_mb=0.0001, critical_threshold_mb=0.0002)
    warning = monitor.check_memory_usage("op")
    assert warning is not None

    critical = mm.MemoryMonitor(warning_threshold_mb=0.00001, critical_threshold_mb=0.0002)
    msg = critical.check_memory_usage("op")
    assert msg is not None

    with mm.memory_monitor("op", warning_threshold_mb=0.0, critical_threshold_mb=0.0):
        pass

    with mm.large_allocation_scope():
        pass

    monkeypatch.setattr(mm, "_PSUTIL_AVAILABLE", False)
    assert mm.get_rss_mb() == 0.0
    assert mm.cap_workers_by_ram(8, 100.0) == 8
    m2 = mm.MemoryMonitor()
    assert m2.get_memory_stats().rss_mb == 0


def test_ignore_custom_files_and_hidden_walk(tmp_path: Path) -> None:
    (tmp_path / "custom.ignore").write_text("*.gen\n", encoding="utf-8")
    spec = ignore_mod.load_ignore_spec(tmp_path, ignore_files=["custom.ignore"])
    assert ignore_mod.is_ignored(tmp_path / "x.gen", tmp_path, spec) is True

    # unreadable ignore file is skipped gracefully
    (tmp_path / "other.ignore").mkdir()
    spec2 = ignore_mod.load_ignore_spec(tmp_path, ignore_files=["other.ignore"])
    assert spec2 is not None

    # hidden dirs are skipped when skip_hidden=True, kept otherwise
    (tmp_path / ".hidden").mkdir(exist_ok=True)
    (tmp_path / ".hidden" / "in.py").write_text("x", encoding="utf-8")
    (tmp_path / "vis").mkdir(exist_ok=True)
    (tmp_path / "vis" / "out.py").write_text("x", encoding="utf-8")
    seen_hidden = []
    for dirpath, dirnames, filenames in ignore_mod.walk_ignored_filtered(
        tmp_path, spec2, skip_hidden=False
    ):
        for d in dirnames:
            if d == ".hidden":
                seen_hidden.append(d)
    assert seen_hidden

    seen_no_hidden = []
    for dirpath, dirnames, filenames in ignore_mod.walk_ignored_filtered(
        tmp_path, spec2, skip_hidden=True
    ):
        seen_no_hidden.extend(dirnames)
    assert ".hidden" not in seen_no_hidden


def test_write_atomically_preserves_mode(tmp_path: Path) -> None:
    target = tmp_path / "mode.txt"
    target.write_text("x", encoding="utf-8")
    target.chmod(0o600)
    assert file_io.write_atomically(target, "y") is True
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert target.read_text() == "y"
