"""ARCH-ORCH-005: orchestrators consume public bundle/service APIs, not privates."""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_ORCH = _REPO / "batho" / "orchestrator"


def test_arch_orch_005_bundle_exposes_public_read_write_api():
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle

    for name in (
        "list_runs",
        "read_table",
        "active_table_path",
        "invalidate_reader",
        "writer_for",
    ):
        assert callable(getattr(BathoBundle, name, None)), f"missing BathoBundle.{name}"


def test_arch_orch_005_no_private_boundary_access_in_orchestrator():
    forbidden = {
        "db._reader": re.compile(r"\bdb\._reader\b"),
        "db._writers": re.compile(r"\bdb\._writers\b"),
        "db._manager": re.compile(r"\bdb\._manager\b"),
        "indexer._cache": re.compile(r"\bindexer\._cache\b"),
        "indexer._indexed_files": re.compile(r"\bindexer\._indexed_files\b"),
        "indexer._precompiled_hashes": re.compile(r"\bindexer\._precompiled_hashes\b"),
        "bsg_map._": re.compile(r"\bbsg_map(?:_batch)?\._"),
        "private helper import": re.compile(
            r"from batho\.orchestrator\.(?:build|plugins_apply) import _"
        ),
        "private writer projection": re.compile(r"_AGENT_METADATA_EXTRA_KEYS|_STUB_POSTPASS_META_KEYS"),
    }
    violations: list[str] = []
    for path in sorted(_ORCH.glob("*.py")):
        if path.name == "shared.py":
            continue
        text = path.read_text(encoding="utf-8")
        for label, pattern in forbidden.items():
            for m in pattern.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                violations.append(f"{path.name}:{line}: {label}")
    assert not violations, violations


def test_arch_orch_005_public_graph_loader_service():
    from batho.orchestrator import shared

    assert callable(getattr(shared, "load_graph_from_artifact", None))
    for path in sorted((_REPO / "batho" / "modules" / "enrich").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "_load_graph_from_artifact" not in text, path.name
