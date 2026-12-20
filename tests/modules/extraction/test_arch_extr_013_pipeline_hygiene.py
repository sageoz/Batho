"""ARCH-EXTR-013 regression: pipeline/parser_factory hygiene.

Pins dead worker-parameter removal, honest stale headers, single root binding,
logged logging-config degradation, and dead shebang pattern cleanup.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

import structlog.testing

from batho.modules.extraction import pipeline
from batho.modules.extraction.submodules.parser_factory import detector

_EXTRACTION_DIR = Path(pipeline.__file__).resolve().parent
_PARSER_FACTORY_DIR = _EXTRACTION_DIR / "submodules" / "parser_factory"


def test_arch_extr_013_dead_worker_parameters_removed() -> None:
    worker_params = inspect.signature(
        pipeline.process_file_single_pass_worker
    ).parameters
    assert "bsg_cache_cfg" not in worker_params

    serialize_params = inspect.signature(
        pipeline._serialize_extraction_result
    ).parameters
    assert "file_security_audit" not in serialize_params


def test_arch_extr_013_no_stale_header_titles() -> None:
    targets = {
        pipeline.__file__: "batho/modules/extraction/pipeline.py",
        _EXTRACTION_DIR / "extractor.py": "batho/modules/extraction/extractor.py",
        _PARSER_FACTORY_DIR / "factory.py": (
            "batho/modules/extraction/submodules/parser_factory/factory.py"
        ),
        _PARSER_FACTORY_DIR / "_common.py": (
            "batho/modules/extraction/submodules/parser_factory/_common.py"
        ),
        _PARSER_FACTORY_DIR / "_queries.py": (
            "batho/modules/extraction/submodules/parser_factory/_queries.py"
        ),
        _PARSER_FACTORY_DIR / "detector.py": (
            "batho/modules/extraction/submodules/parser_factory/detector.py"
        ),
        _PARSER_FACTORY_DIR / "registry.py": (
            "batho/modules/extraction/submodules/parser_factory/registry.py"
        ),
    }
    problems: list[str] = []
    for raw_path, expected_title in targets.items():
        tree = ast.parse(Path(raw_path).read_text(encoding="utf-8"))
        doc = ast.get_docstring(tree) or ""
        if not doc.startswith(expected_title):
            problems.append(f"{Path(raw_path).name}: docstring must start with {expected_title!r}")
    assert not problems, "stale headers:\n" + "\n".join(problems)


def test_arch_extr_013_single_active_root_binding(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[str] = []

    def _fake_set_active_root(root: Any) -> None:
        calls.append(str(root))

    import batho.core.config as config_pkg
    import batho.core.config.loader as config_loader

    monkeypatch.setattr(config_pkg, "set_active_root", _fake_set_active_root)
    monkeypatch.setattr(config_loader, "set_active_root", _fake_set_active_root)
    monkeypatch.setattr(pipeline, "_WORKER_LOGGING_INITIALIZED", False)
    monkeypatch.setattr(pipeline, "_WORKER_CACHE", None)
    monkeypatch.setattr(pipeline, "_WORKER_RULES_CACHE", None)
    monkeypatch.setattr(pipeline, "_WORKER_PLUGIN_HOST", None)
    monkeypatch.setattr(pipeline, "_WORKER_ROOT_PATH", None)
    monkeypatch.setattr(
        "batho.core.config.get_config_for_root", lambda *_a, **_k: {}
    )

    pipeline._initialize_worker(None, None, root_path=str(tmp_path))
    assert calls == [str(tmp_path)]


def test_arch_extr_013_logging_config_failure_is_logged(
    monkeypatch: Any,
) -> None:
    def _explode(_config: Any) -> None:
        raise RuntimeError("logging unavailable")

    monkeypatch.setattr(pipeline, "_WORKER_LOGGING_INITIALIZED", False)
    monkeypatch.setattr(pipeline, "_WORKER_CACHE", None)
    monkeypatch.setattr(pipeline, "_WORKER_RULES_CACHE", None)
    monkeypatch.setattr(pipeline, "configure_logging", _explode)

    with structlog.testing.capture_logs() as logs:
        pipeline._initialize_worker(None, None)

    assert any(
        entry.get("event") == "worker_logging_config_failed" for entry in logs
    ), logs


def test_arch_extr_013_dead_shebang_patterns_removed() -> None:
    pattern_bytes = {pattern.pattern for pattern, _lang in detector._SHEBANG_PATTERNS}
    assert rb"^#!.*\bpython3\b" not in pattern_bytes
    assert rb"^#!.*\bperl5\b" not in pattern_bytes

    assert detector.detect_by_shebang(b"#!/usr/bin/env python3\n").language == "python"
    assert detector.detect_by_shebang(b"#!/usr/bin/perl5\n").language == "perl"
