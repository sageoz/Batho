"""ARCH-ORCH-009: patch.py hygiene — unused parameter removal and
single-sourced FileChangeType / imports."""

from __future__ import annotations

import inspect
from pathlib import Path

from tests.support.paths import REPO_ROOT

_REPO = REPO_ROOT


def test_project_scope_helper_has_no_unused_param() -> None:
    from batho.orchestrator import patch as patch_mod

    params = list(
        inspect.signature(patch_mod._load_project_scope_from_store).parameters
    )
    assert params == ["db", "changed_file_paths"]


def test_file_change_type_single_source() -> None:
    from batho.modules.storage.arrow_bundle.incremental import (
        FileChangeType as IncrementalFileChangeType,
    )
    from batho.orchestrator.patch import FileChangeType

    assert FileChangeType is IncrementalFileChangeType
    source = (_REPO / "batho" / "orchestrator" / "patch.py").read_text(encoding="utf-8")
    assert "class FileChangeType" not in source
    assert (
        "from batho.modules.storage.arrow_bundle.incremental import FileChangeType"
        in source
    )


def test_no_redundant_reimports_or_redundant_except() -> None:
    source = (_REPO / "batho" / "orchestrator" / "patch.py").read_text(encoding="utf-8")
    assert (
        "from batho.modules.graph.builder.codegraph import InMemoryGraph" not in source
    )
    assert (
        source.count(
            "from batho.modules.storage.arrow_bundle import resolve_bundle_dir"
        )
        <= 1
    )
    assert "except (ImportError, Exception)" not in source
