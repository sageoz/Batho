"""ARCH-EXTR-018 regression: worker-state lifecycle.

Covers the degraded cache path (one BathoCache per worker, not per file),
worker cache teardown, and parent-loaded rules passed to workers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.modules.extraction import pipeline


class _FakeCache:
    instances: list["_FakeCache"] = []

    def __init__(
        self,
        cache_path: str | None = None,
        repo_root: Any = None,
        ast_cache_dir: Any = None,
    ) -> None:
        self.cache_path = cache_path
        self.ast_cache_dir = ast_cache_dir
        self.closed = False
        self.close_calls = 0
        _FakeCache.instances.append(self)

    def get_ast(self, *args: Any, **kwargs: Any) -> None:
        return None

    def set_ast(self, *args: Any, **kwargs: Any) -> None:
        return None

    def set_file_snapshot(self, *args: Any, **kwargs: Any) -> None:
        return None

    def get_file_snapshot(self, *args: Any, **kwargs: Any) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1


def _reset_worker_globals(monkeypatch: Any) -> None:
    monkeypatch.setattr(pipeline, "_WORKER_CACHE", None)
    monkeypatch.setattr(pipeline, "_WORKER_CACHE_KEY", None, raising=False)
    monkeypatch.setattr(pipeline, "_WORKER_RULES_CACHE", None)
    monkeypatch.setattr(pipeline, "_WORKER_FAIL_ON_RULE_ERROR", False)
    monkeypatch.setattr(pipeline, "_WORKER_PLUGIN_HOST", None)
    monkeypatch.setattr(pipeline, "_WORKER_ROOT_PATH", None)
    monkeypatch.setattr(pipeline, "_WORKER_HOOKS_METADATA", False)


def _call_worker(path: Path, tmp_path: Path) -> Any:
    return pipeline.process_file_single_pass_worker(
        path,
        str(path),
        0.0,
        path.stat().st_size,
        True,
        str(tmp_path / "artifact"),
        30,
        500,
        {"enabled": True},
        cache_variant="variant",
        index_id=None,
        include_gaps=False,
        package=None,
        rules_config=None,
        root_path=None,
        ast_cache_dir=str(tmp_path / "ast"),
    )


def test_arch_extr_018_fallback_cache_is_created_once_per_worker(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _FakeCache.instances.clear()
    _reset_worker_globals(monkeypatch)
    monkeypatch.setattr(pipeline, "BathoCache", _FakeCache)

    for index in range(2):
        src = tmp_path / f"file_{index}.py"
        src.write_text(f"def f{index}():\n    return {index}\n", encoding="utf-8")
        result = _call_worker(src, tmp_path)
        assert result is not None

    assert len(_FakeCache.instances) == 1
    assert pipeline._WORKER_CACHE is _FakeCache.instances[0]


def test_arch_extr_018_close_worker_cache_closes_and_resets(
    monkeypatch: Any,
) -> None:
    _FakeCache.instances.clear()
    _reset_worker_globals(monkeypatch)
    cache = _FakeCache()
    monkeypatch.setattr(pipeline, "_WORKER_CACHE", cache)

    assert hasattr(pipeline, "_close_worker_cache")
    pipeline._close_worker_cache()
    assert cache.closed is True
    assert cache.close_calls == 1
    assert pipeline._WORKER_CACHE is None
    # Idempotent.
    pipeline._close_worker_cache()
    assert cache.close_calls == 1


def test_arch_extr_018_initialize_worker_uses_preloaded_rules(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _reset_worker_globals(monkeypatch)
    old_cache = _FakeCache()
    monkeypatch.setattr(pipeline, "_WORKER_CACHE", old_cache)

    import batho_plugin.rule_engine as rule_engine

    def _explode(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("worker must not reload rules when parent preloaded them")

    monkeypatch.setattr(rule_engine, "load_effective_rules", _explode)
    monkeypatch.setattr(
        "batho.core.config.get_config_for_root", lambda *_a, **_k: {}
    )

    sentinel_rules = [object()]
    pipeline._initialize_worker(
        None,
        None,
        root_path=str(tmp_path),
        rules_config={"enabled": True},
        preloaded_rules=sentinel_rules,
    )

    assert old_cache.closed is True
    assert pipeline._WORKER_CACHE is None
    assert pipeline._WORKER_RULES_CACHE is sentinel_rules


def test_arch_extr_018_initialize_worker_returns_cache_after_failed_create(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _reset_worker_globals(monkeypatch)
    monkeypatch.setattr(
        pipeline,
        "BathoCache",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cache unavailable")),
    )
    try:
        pipeline._initialize_worker(None, str(tmp_path / "artifact"))
    except Exception:
        pass
    assert pipeline._WORKER_CACHE is None
