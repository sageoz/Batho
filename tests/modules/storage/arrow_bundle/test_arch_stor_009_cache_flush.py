"""Storage Wave 2E tests for immediate cache-only file tracking flush (ARCH-STOR-009).

Invariants:
- File tracking writes outside a run lifecycle are durable immediately.
- Closing a cache never drops pending file tracking.
- Run-scoped writes remain buffered until run completion (no per-record commit
  storm while an active run exists).
"""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.cache.unified_cache import BathoCache


def test_arch_stor_009_cache_only_set_file_hash_survives_reopen(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cache = BathoCache(cache_path=str(repo), repo_root=repo)
    cache.set_file_hash("src/a.py", "hash_a", 123.0, 42, is_indexed=True)
    cache.close()

    reopened = BathoCache(cache_path=str(repo), repo_root=repo)
    assert reopened.get_file_hash("src/a.py") == "hash_a"
    reopened.close()

    fresh = BathoBundle(repo)
    assert fresh.get_file_tracking("src/a.py") is not None
    assert fresh.get_all_file_hashes().get("src/a.py") == "hash_a"


def test_arch_stor_009_cache_only_write_flushes_immediately(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cache = BathoCache(cache_path=str(repo), repo_root=repo)
    cache.set_file_hash("src/b.py", "hash_b", 456.0, 7, is_indexed=False)

    fresh = BathoBundle(repo)
    row = fresh.get_file_tracking("src/b.py")
    assert row is not None
    assert row["content_hash"] == "hash_b"
    assert not row["is_indexed"]
    cache.close()


def test_arch_stor_009_cache_save_all_survives_close(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    cache = BathoCache(cache_path=str(repo), repo_root=repo)
    cache.save_all({"mod.py": "hash_mod"}, repo, is_indexed=True)
    cache.close()

    fresh = BathoBundle(repo)
    assert fresh.get_all_file_hashes().get("mod.py") == "hash_mod"


def test_arch_stor_009_run_scoped_writes_still_buffer_until_complete(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    db = BathoBundle(repo)
    db.create_run("r1", root_path=str(repo))
    gen_after_create = db._manager.load_manifest()["generation"]

    db.upsert_file_tracking(
        [
            {
                "file_path": "src/c.py",
                "content_hash": "hash_c",
                "mtime_ns": 1,
                "inode": None,
                "size": 3,
                "is_indexed": True,
                "last_run_id": "r1",
            }
        ]
    )
    assert db._manager.load_manifest()["generation"] == gen_after_create

    db.complete_run("r1", file_count=1)
    generation_after_complete = db._manager.load_manifest()["generation"]
    db.close()
    assert db._manager.load_manifest()["generation"] == generation_after_complete
    fresh = BathoBundle(repo)
    assert fresh.get_all_file_hashes().get("src/c.py") == "hash_c"
