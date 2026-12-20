"""tests/core/config/test_arch_core_002_config_provider.py — ARCH-CORE-002.

Root-keyed, thread-safe config provider: switching roots keeps other roots
cached, worker threads inherit the active root, and no ambient cwd root
silently resolves configuration.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from batho.core.config import (
    get_active_root,
    get_config_cached,
    set_active_root,
)


def _write_repo(root: Path, size_kb: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "batho.yaml").write_text(
        f"indexer:\n  max_file_size_kb: {size_kb}\n", encoding="utf-8"
    )


def test_arch_core_002_switching_root_keeps_other_roots_cached(
    tmp_path: Path,
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_repo(repo_a, 1111)
    _write_repo(repo_b, 2222)

    set_active_root(repo_a)
    assert get_config_cached()["indexer"]["max_file_size_kb"] == 1111

    (repo_a / "batho.yaml").write_text(
        "indexer:\n  max_file_size_kb: 9999\n", encoding="utf-8"
    )

    set_active_root(repo_b)
    assert get_config_cached()["indexer"]["max_file_size_kb"] == 2222

    set_active_root(repo_a)
    assert get_config_cached()["indexer"]["max_file_size_kb"] == 1111


def test_arch_core_002_config_provider_api_is_root_keyed(tmp_path: Path) -> None:
    from batho.core.config.loader import ConfigProvider

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_repo(repo_a, 1111)
    _write_repo(repo_b, 2222)

    provider = ConfigProvider()
    assert provider.get(repo_a)["indexer"]["max_file_size_kb"] == 1111

    (repo_a / "batho.yaml").write_text(
        "indexer:\n  max_file_size_kb: 9999\n", encoding="utf-8"
    )
    assert provider.get(repo_a)["indexer"]["max_file_size_kb"] == 1111
    assert provider.get(repo_b)["indexer"]["max_file_size_kb"] == 2222
    assert provider.get(repo_b)["indexer"]["max_file_size_kb"] == 2222
    cached = provider.cached_roots()
    assert repo_a.resolve() in cached
    assert repo_b.resolve() in cached


def test_arch_core_002_worker_thread_sees_active_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    cwd_dir = tmp_path / "cwd_dir"
    _write_repo(repo, 4321)
    _write_repo(cwd_dir, 999)

    set_active_root(repo)
    monkeypatch.chdir(cwd_dir)

    seen: dict[str, object] = {}

    def _worker() -> None:
        seen["root"] = str(get_active_root())
        seen["size"] = get_config_cached()["indexer"]["max_file_size_kb"]

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join()

    assert seen["root"] == str(repo.resolve())
    assert seen["size"] == 4321


def test_arch_core_002_no_ambient_cwd_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.core.config.loader import ConfigRootNotSetError

    _write_repo(tmp_path, 999)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigRootNotSetError):
        get_active_root()
    with pytest.raises(ConfigRootNotSetError):
        get_config_cached()
    set_active_root(None)


def test_arch_core_002_explicit_root_cache_is_thread_safe(tmp_path: Path) -> None:
    from batho.core.config.loader import ConfigProvider

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_repo(repo_a, 1111)
    _write_repo(repo_b, 2222)

    provider = ConfigProvider()
    barrier = threading.Barrier(4)
    results: dict[int, int] = {}

    def _worker(index: int, root: Path) -> None:
        barrier.wait()
        results[index] = provider.get(root)["indexer"]["max_file_size_kb"]

    threads = [
        threading.Thread(target=_worker, args=(0, repo_a)),
        threading.Thread(target=_worker, args=(1, repo_b)),
        threading.Thread(target=_worker, args=(2, repo_a)),
        threading.Thread(target=_worker, args=(3, repo_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == {0: 1111, 1: 2222, 2: 1111, 3: 2222}


def test_arch_core_002_public_facade_exposes_root_keyed_api() -> None:
    import batho.core.config as config_pkg

    for name in (
        "ConfigProvider",
        "ConfigRootNotSetError",
        "get_config_for_root",
        "get_config_cached",
        "get_config_with_root",
        "reload_config",
        "get_active_root",
        "set_active_root",
    ):
        assert hasattr(config_pkg, name)
        assert name in config_pkg.__all__
    assert "_get_config_cached_for_root" not in config_pkg.__all__
