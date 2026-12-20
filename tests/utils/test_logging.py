"""Regression tests for batho.utils.logging."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
import structlog

from batho.utils.logging import configure_logging


@pytest.fixture
def _restore_logging_state() -> Iterator[None]:
    root = logging.getLogger()
    old_config = structlog.get_config()
    old_handlers = list(root.handlers)
    old_level = root.level
    old_logger_levels = {
        name: logger.level
        for name, logger in logging.root.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in old_handlers:
                try:
                    handler.close()
                except OSError:
                    pass
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
        for name, logger in logging.root.manager.loggerDict.items():
            if isinstance(logger, logging.Logger) and name in old_logger_levels:
                logger.setLevel(old_logger_levels[name])
        structlog.configure(**old_config)


def test_arch_core_001_unsafe_log_file_warns_without_raising(
    tmp_path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _restore_logging_state: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    configure_logging(
        {
            "level": logging.INFO,
            "json_format": True,
            "file": "../evil.log",
        }
    )
    captured = capsys.readouterr()
    assert "log_file_path_unsafe" in captured.err
    assert "../evil.log" in captured.err
    assert not (tmp_path.parent / "evil.log").exists()
