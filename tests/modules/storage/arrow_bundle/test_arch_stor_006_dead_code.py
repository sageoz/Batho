"""ARCH-STOR-006: dead/unused symbols and no-op code removed from storage."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from batho.modules.storage.arrow_bundle import schemas as bundle_schemas
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.modules.storage.arrow_store.store import BsgScratchStore
from batho.modules.storage.cache.unified_cache import BathoCache

_STORAGE_ROOT = Path(__file__).resolve().parents[4] / "batho" / "modules" / "storage"


def _read(relative: str) -> str:
    return (_STORAGE_ROOT / relative).read_text(encoding="utf-8")


def test_arch_stor_006_string_dict_schema_removed_and_docstring_matches_schemas() -> None:
    assert not hasattr(bundle_schemas, "STRING_DICT_SCHEMA")

    documented = set(re.findall(r"^\s{2}([a-z_]+)\s+—", bundle_schemas.__doc__ or "", re.M))
    assert documented == set(bundle_schemas.ALL_SCHEMAS)
    assert "string_dict" not in (bundle_schemas.__doc__ or "")


def test_arch_stor_006_manager_drops_unused_all_schemas_import() -> None:
    source = _read("arrow_bundle/manager.py")
    assert "ALL_SCHEMAS" not in source


def test_arch_stor_006_complete_run_has_no_noop_stream_rewrite() -> None:
    source = inspect.getsource(BathoBundle.complete_run)
    assert "p = path" not in source
    assert "streams[name] = p" not in source


def test_arch_stor_006_bundle_property_pair_has_single_definition() -> None:
    source = _read("arrow_bundle/bundle.py")
    assert len(re.findall(r"^\s+def repo_root\(", source, re.M)) == 1
    assert len(re.findall(r"^\s+def artifact_dir\(", source, re.M)) == 1
    assert isinstance(BathoBundle.repo_root, property)
    assert isinstance(BathoBundle.artifact_dir, property)


def test_arch_stor_006_generic_stream_loader_drops_unused_ncols() -> None:
    params = list(inspect.signature(BsgScratchStore._load_stream_rows_generic).parameters)
    assert params == ["self", "path"]
    source = _read("arrow_store/store.py")
    assert "ncols" not in source


def test_arch_stor_006_dead_cache_facade_methods_removed() -> None:
    for method in (
        "invalidate_cache",
        "delete_file_hash",
        "get_all_file_hashes",
        "get_unindexed_files",
        "load_all",
    ):
        assert not hasattr(BathoCache, method)
    for method in ("get_file_hash", "set_file_hash", "save_all"):
        assert callable(getattr(BathoCache, method, None))

    source = _read("cache/unified_cache.py")
    assert "import fnmatch" not in source
    assert "_DB_CACHE" not in source
    assert "_BUNDLE_CACHE" in source
    assert "delegates to BathoDatabase" not in source
