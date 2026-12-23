"""benchmarks/workloads/storage_roundtrip.py — Arrow bundle write/read throughput.

Writes deterministic entity and relationship rows through the Arrow bundle
writer, reads them back through the IPC reader, and reports write/read
throughput in MB/s (``write_mb_s`` is the budget metric).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

DEFAULT_ENTITIES = 50_000
DEFAULT_RELATIONSHIPS = 50_000
DEFAULT_FILES = 100


def _entity_rows(count: int, n_files: int = DEFAULT_FILES) -> list[dict[str, Any]]:
    return [
        {
            "file_id": i % n_files,
            "entity_id": f"ent|mod_{i % n_files}.py::fn_{i}",
            "name": f"fn_{i}",
            "entity_type": "FUNCTION",
            "start_line": (i % 500) + 1,
            "end_line": (i % 500) + 1,
            "signature": f"def fn_{i}(value)",
            "content_hash": None,
            "is_exported": i % 2 == 0,
            "fqn": f"mod_{i % n_files}.fn_{i}",
            "metadata_json": None,
        }
        for i in range(count)
    ]


def _relationship_rows(
    count: int,
    entity_count: int,
    n_files: int = DEFAULT_FILES,
) -> list[dict[str, Any]]:
    if entity_count < 1:
        return []
    return [
        {
            "file_id": i % n_files,
            "source_id": f"ent|mod_{i % n_files}.py::fn_{i}",
            "target_id": f"ent|mod_{(i + 1) % n_files}.py::fn_{(i + 1) % entity_count}",
            "relation_type": "CALLS",
            "metadata_json": None,
            "roles": 1,
            "confidence": 1.0,
        }
        for i in range(count)
    ]


def _throughput_mb_s(total_bytes: int, seconds: float) -> float:
    return round((total_bytes / 1e6) / max(seconds, 0.001), 1)


def measure(
    root: Path,
    *,
    entities: int = DEFAULT_ENTITIES,
    relationships: int = DEFAULT_RELATIONSHIPS,
    n_files: int = DEFAULT_FILES,
) -> dict[str, float]:
    from batho.modules.storage.arrow_bundle.schemas import AGENT_VIEWS_SCHEMA, RELS_VIEWS_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import read_ipc_table, write_simple_ipc

    artifact_dir = root / ".batho" / "artifact"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    agent_path = artifact_dir / "agent_views.v1.ipc"
    rels_path = artifact_dir / "rels_views.v1.ipc"

    entity_rows = _entity_rows(entities, n_files)
    rel_rows = _relationship_rows(relationships, entities, n_files)

    started = time.perf_counter()
    write_simple_ipc(entity_rows, AGENT_VIEWS_SCHEMA, agent_path)
    write_simple_ipc(rel_rows, RELS_VIEWS_SCHEMA, rels_path)
    write_s = time.perf_counter() - started
    total_bytes = agent_path.stat().st_size + rels_path.stat().st_size

    started = time.perf_counter()
    agent_table = read_ipc_table(agent_path)
    rels_table = read_ipc_table(rels_path)
    read_s = time.perf_counter() - started
    rows_read = agent_table.num_rows + rels_table.num_rows

    return {
        "write_mb_s": _throughput_mb_s(total_bytes, write_s),
        "read_mb_s": _throughput_mb_s(total_bytes, read_s),
        "roundtrip_bytes": float(total_bytes),
        "entities": float(len(entity_rows)),
        "relationships": float(len(rel_rows)),
        "rows_read": float(rows_read),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--entities", type=int, default=DEFAULT_ENTITIES)
    parser.add_argument("--relationships", type=int, default=DEFAULT_RELATIONSHIPS)
    parser.add_argument("--files", type=int, default=DEFAULT_FILES)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="batho-storage-") as td:
        root = Path(td) / "repo"
        root.mkdir()
        result = measure(
            root,
            entities=args.entities,
            relationships=args.relationships,
            n_files=args.files,
        )
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
