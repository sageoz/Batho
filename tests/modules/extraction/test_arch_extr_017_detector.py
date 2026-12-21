"""ARCH-EXTR-017 regression tests: detector filtering, confidence gate, magic bytes."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.extraction.submodules.parser_factory import detector, registry


def test_arch_extr_017_unextractable_special_names_not_detected() -> None:
    for name in (
        "Dockerfile",
        "Dockerfile.dev",
        "docker-compose.yml",
        ".env",
        ".env.local",
        "Makefile",
        "GNUmakefile",
        ".gitignore",
        ".dockerignore",
        ".python-version",
    ):
        assert detector.detect_by_special_filename(Path(name), b"") is None
    assert detector.detect_by_special_filename(Path("PKGBUILD"), b"").language == "bash"
    assert detector.detect_by_special_filename(Path("build"), b"").language == "bash"


def test_arch_extr_017_env_and_dockerfile_emit_no_availability_warning(
    monkeypatch,
) -> None:
    registry.reset_language_availability_cache()
    warnings: list[tuple[str, dict]] = []
    original_warning = registry._logger.warning

    def _capture(event: str, **kwargs):
        warnings.append((event, kwargs))
        return original_warning(event, **kwargs)

    monkeypatch.setattr(registry._logger, "warning", _capture)
    try:
        assert detector.default_detector.get_extractor(Path(".env"), b"X=1\n") is None
        assert (
            detector.default_detector.get_extractor(
                Path("Dockerfile"), b"FROM python:3.12\n"
            )
            is None
        )
        assert not [
            event for event, _ in warnings if event == "language_not_available"
        ]
    finally:
        registry.reset_language_availability_cache()


def test_arch_extr_017_availability_failure_cached_and_warned_once(
    monkeypatch,
) -> None:
    registry.reset_language_availability_cache()
    warnings: list[tuple[str, dict]] = []
    original_warning = registry._logger.warning
    calls: list[str] = []

    def _capture(event: str, **kwargs):
        warnings.append((event, kwargs))
        return original_warning(event, **kwargs)

    def _boom(identifier: str):
        calls.append(identifier)
        raise RuntimeError("no parser")

    monkeypatch.setattr(registry, "get_language", _boom)
    monkeypatch.setattr(registry._logger, "warning", _capture)
    try:
        assert registry.is_language_available("docker") is False
        assert registry.is_language_available("docker") is False
        assert calls == ["docker"]
        assert len(
            [event for event, _ in warnings if event == "language_not_available"]
        ) == 1
        assert registry._language_available_cache["docker"] is False
    finally:
        registry.reset_language_availability_cache()


def test_arch_extr_017_plugin_result_respects_min_confidence_and_extractability(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        detector,
        "_detect_via_plugin",
        lambda fp: detector.DetectionResult(
            language="python", confidence=0.4, method="plugin"
        ),
    )
    strict = detector.LanguageDetector(min_confidence=0.8)
    assert strict.detect(Path("file.unknown"), b"plain text") is None

    monkeypatch.setattr(
        detector,
        "_detect_via_plugin",
        lambda fp: detector.DetectionResult(
            language="python", confidence=1.0, method="plugin"
        ),
    )
    result = strict.detect(Path("file.unknown"), b"plain text")
    assert result is not None and result.language == "python"

    monkeypatch.setattr(
        detector,
        "_detect_via_plugin",
        lambda fp: detector.DetectionResult(
            language="docker", confidence=1.0, method="plugin"
        ),
    )
    assert strict.detect(Path("Dockerfile"), b"FROM x") is None


def test_arch_extr_017_magic_bytes_no_bogus_source_mappings() -> None:
    for payload in (
        b"%PDF-1.7\n",
        b"PK\x03\x04rest",
        b"\x1f\x8b\x08\x00rest",
        b"\x7fELF\x02\x01",
        b"\xca\xfe\xba\xbe",
    ):
        assert detector.detect_by_magic_bytes(payload) is None


def test_arch_extr_017_strategies_annotation_uses_callable_type() -> None:
    import typing

    annotations = typing.get_type_hints(detector.LanguageDetector)
    assert "STRATEGIES" in annotations
    assert "callable" not in str(detector.LanguageDetector.STRATEGIES)
    strategy_str = str(annotations["STRATEGIES"])
    assert "Callable" in strategy_str
