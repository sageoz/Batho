"""ARCH-TOOL-008 regression: ownership-coarsening A/B shim fidelity."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "measure_ownership_coarsening.py"


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "measure_ownership_coarsening_tool", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_artifact(root: Path) -> Path:
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    write_simple_ipc(
        [
            {
                "file_id": 1,
                "file_path": "pkg/alpha.py",
                "content_hash": "h1",
                "mtime_ns": None,
                "inode": None,
                "size": 10,
                "is_indexed": True,
                "last_run_uuid": None,
                "updated_at": "2026-12-19T00:00:00+00:00",
                "encoding": "utf-8",
            },
            {
                "file_id": 2,
                "file_path": "pkg/beta.py",
                "content_hash": "h2",
                "mtime_ns": None,
                "inode": None,
                "size": 10,
                "is_indexed": True,
                "last_run_uuid": None,
                "updated_at": "2026-12-19T00:00:00+00:00",
                "encoding": "utf-8",
            },
        ],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    write_simple_ipc(
        [
            {
                "file_id": 1,
                "entity_id": "ent|pkg/alpha.py::foo",
                "name": "foo",
                "entity_type": "FUNCTION",
                "start_line": 1,
                "end_line": 2,
                "signature": None,
                "content_hash": None,
                "is_exported": False,
                "fqn": None,
                "metadata_json": json.dumps(
                    {"bsg.category": "source", "bsg.quarantined": True}
                ),
            },
            {
                "file_id": 2,
                "entity_id": "ent|pkg/beta.py::bar",
                "name": "bar",
                "entity_type": "CLASS",
                "start_line": 1,
                "end_line": 2,
                "signature": None,
                "content_hash": None,
                "is_exported": False,
                "fqn": None,
                "metadata_json": None,
            },
        ],
        ALL_SCHEMAS["agent_views"],
        artifact / "agent_views.v1.ipc",
    )
    write_simple_ipc(
        [
            {
                "file_id": 1,
                "source_id": "ent|pkg/alpha.py::foo",
                "target_id": "ent|pkg/beta.py::bar",
                "relation_type": "CONTAINS",
                "metadata_json": None,
                "roles": None,
                "confidence": 1.0,
            }
        ],
        ALL_SCHEMAS["rels_views"],
        artifact / "rels_views.v1.ipc",
    )
    return artifact


def test_arch_tool_008_load_graph_populates_file_and_metadata(
    tmp_path: Path,
) -> None:
    module = _load_module()
    artifact = _write_artifact(tmp_path)
    graph = module.load_graph(artifact)

    foo = graph.entities["ent|pkg/alpha.py::foo"]
    bar = graph.entities["ent|pkg/beta.py::bar"]
    assert foo.file == "pkg/alpha.py"
    assert bar.file == "pkg/beta.py"
    assert foo.metadata == {"bsg.category": "source", "bsg.quarantined": True}
    assert bar.metadata == {}


def test_arch_tool_008_load_rows_logs_failed_read(
    tmp_path: Path, monkeypatch: Any
) -> None:
    module = _load_module()
    bad = tmp_path / "agent_views.ipc"
    bad.write_bytes(b"not an arrow ipc file")

    warnings: list[tuple[tuple, dict]] = []

    class _FakeLogger:
        def warning(self, event: str, **kwargs: Any) -> None:
            warnings.append(((event,), kwargs))

        def debug(self, event: str, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(module, "logger", _FakeLogger(), raising=False)
    assert module._load_rows(bad) == []
    assert any("load" in event[0] or "ipc" in event[0] for event, _ in warnings)
    assert warnings[0][1].get("path") == str(bad)
