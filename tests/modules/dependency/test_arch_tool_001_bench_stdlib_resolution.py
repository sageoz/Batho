"""ARCH-TOOL-001 regression: stdlib benchmark artifact mode runs with real I1/I9."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BENCH = _REPO_ROOT / "benchmarks" / "bench_stdlib_resolution.py"


def _file_row(file_id: int, file_path: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "file_path": file_path,
        "content_hash": f"hash-{file_id}",
        "mtime_ns": None,
        "inode": None,
        "size": 100,
        "is_indexed": True,
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
        "encoding": "utf-8",
    }


def _entity_row(
    file_id: int,
    entity_id: str,
    name: str,
    *,
    entity_type: str = "EXTERNAL_SYMBOL",
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "name": name,
        "entity_type": entity_type,
        "start_line": 1,
        "end_line": 1,
        "signature": None,
        "content_hash": None,
        "is_exported": False,
        "fqn": name,
        "metadata_json": None,
    }


def _write_minimal_artifact(root: Path) -> Path:
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    write_simple_ipc(
        [
            _file_row(1, "pkg/main.py"),
            _file_row(2, "pkg/main.go"),
        ],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    write_simple_ipc(
        [
            _entity_row(1, "ent|pkg/main.py::os", "os.path.join"),
            _entity_row(2, "ent|pkg/main.go::fmt", "fmt.Println"),
        ],
        ALL_SCHEMAS["agent_views"],
        artifact / "agent_views.v1.ipc",
    )
    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": 1,
        "active_files": {
            "file_tracking": "file_tracking.v1.ipc",
            "agent_views": "agent_views.v1.ipc",
        },
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return artifact


def test_arch_tool_001_artifact_mode_emits_real_i1_and_i9(tmp_path: Path):
    artifact = _write_minimal_artifact(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(_BENCH), str(artifact)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(_REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "I1 (resolution rate): 2/2 = 100.0%" in out
    assert "I9 (per-language resolution):" in out
    assert "  python: 1/1" in out
    assert "  go: 1/1" in out
    assert "no language-specific entities found" not in out

    source = _BENCH.read_text(encoding="utf-8")
    assert "from __future__ import annotations" in source
