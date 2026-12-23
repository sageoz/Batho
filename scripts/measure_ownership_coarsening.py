"""A/B measurement for ownership coarsening (spec-04 B3).

Loads entities + relationships from the live artifact IPC rows into a
minimal in-memory graph shim, then runs detect_communities twice —
ownership_coarsening on vs off — reporting:

- fragmented ownership trees (the pathology; post-fix expect 0 when ON)
- community count / largest sizes / singleton count
- detection wall time both ways

Usage:  uv run python scripts/measure_ownership_coarsening.py
Dev tooling — not a shipped CLI.
"""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import pyarrow.ipc as ipc

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from batho.utils.logging import get_logger

logger = get_logger(__name__, component="ownership_coarsening")

STAPLE_TYPES = {
    "CLASS", "STRUCT", "INTERFACE", "TRAIT", "ENUM",
    "FUNCTION", "METHOD", "CONSTRUCTOR",
}


def _load_rows(path: Path) -> list[dict[str, Any]]:
    last_error: Exception | None = None
    for fmt in (ipc.open_stream, ipc.open_file):
        try:
            with fmt(str(path)) as reader:
                return reader.read_all().to_pylist()
        except Exception as exc:
            last_error = exc
    logger.warning("ipc_rows_load_failed", path=str(path), error=str(last_error))
    return []


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if raw is None:
        return {}
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            logger.debug("metadata_json_parse_failed", error=str(exc))
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


class _Ent:
    def __init__(
        self,
        eid: str,
        etype: Any,
        file: str | None,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.id = eid
        self.type = etype
        self.file = file or ""
        self.name = name or eid
        self.metadata = metadata or {}


class _Rel:
    def __init__(self, source_id, target_id, rel_type, confidence=1.0):
        self.source_id = source_id
        self.target_id = target_id
        self.type = rel_type
        self.confidence = confidence


class _Shim:
    pass


def _load_first_table(artifact: Path, pattern: str) -> list[dict[str, Any]]:
    for path in sorted(artifact.glob(pattern)):
        rows = _load_rows(path)
        if rows:
            return rows
    return []


def load_graph(artifact: Path):
    from batho.core.schemas import EntityType, RelationshipType

    file_rows = _load_first_table(artifact, "file_tracking*.ipc")
    file_by_id: dict[int, str] = {}
    for row in file_rows:
        try:
            file_id = int(row["file_id"])
        except (KeyError, TypeError, ValueError):
            continue
        file_by_id[file_id] = str(row.get("file_path") or "")

    rows = _load_first_table(artifact, "agent_views*.ipc")
    rels = _load_first_table(artifact, "rels_views*.ipc")
    if not rows or not rels:
        raise SystemExit("no entity/rel rows found — build the artifact first")
    if rows and not file_by_id:
        logger.warning("file_tracking_rows_missing", artifact=str(artifact))

    g = _Shim()
    entities = {}
    for r in rows:
        try:
            etype = EntityType[r["entity_type"]]
        except KeyError:
            logger.debug(
                "unknown_entity_type_skipped",
                entity_type=r.get("entity_type"),
                entity_id=r.get("entity_id"),
            )
            continue
        file_path = file_by_id.get(r.get("file_id"), "") if r.get("file_id") is not None else ""
        if not file_path:
            file_path = str(r.get("file") or r.get("file_path") or "")
        entities[r["entity_id"]] = _Ent(
            r["entity_id"],
            etype,
            file_path,
            r.get("name"),
            _parse_metadata(r.get("metadata_json")),
        )
    relationships = []
    for r in rels:
        try:
            rtype = RelationshipType[r["relation_type"]]
        except KeyError:
            logger.debug(
                "unknown_relation_type_skipped",
                relation_type=r.get("relation_type"),
            )
            continue
        relationships.append(
            _Rel(r["source_id"], r["target_id"], rtype, r.get("confidence") or 1.0)
        )
    g.entities = entities
    g.relationships = relationships
    by_endpoint: dict[str, int] = defaultdict(int)
    for r in relationships:
        by_endpoint[r.source_id] += 1
        by_endpoint[r.target_id] += 1
    g.degree_by_endpoint = lambda eid: by_endpoint.get(eid, 0)
    return g


def measure(graph) -> dict:
    from batho.core.schemas import RelationshipType
    from batho.modules.graph.community import _build_ownership_atoms, detect_communities

    contains = [r for r in graph.relationships if r.type == RelationshipType.CONTAINS]
    kept = set(graph.entities)
    atom_of = _build_ownership_atoms(kept, graph.entities, contains)

    results = {}
    for flag in (True, False):
        start = time.perf_counter()
        comms = detect_communities(graph, {"ownership_coarsening": flag})
        elapsed = time.perf_counter() - start
        leaf_of: dict[str, int] = {}
        for c in comms:
            for eid in c.member_entity_ids:
                leaf_of.setdefault(eid, c.id)
        members_of: dict[str, list[str]] = defaultdict(list)
        for eid, root in atom_of.items():
            members_of[root].append(eid)
        fragmented = multi = 0
        for root, members in members_of.items():
            if len(members) <= 1:
                continue
            multi += 1
            homes = {leaf_of.get(e) for e in members if e in leaf_of}
            if len(homes) > 1:
                fragmented += 1
        sizes = sorted((len(c.member_entity_ids) for c in comms), reverse=True)
        results[flag] = {
            "communities": len(comms),
            "wall_seconds": round(elapsed, 1),
            "fragmented_trees": fragmented,
            "multi_member_trees": multi,
            "largest": sizes[:5],
            "singletons_lt3": sum(1 for s in sizes if s < 3),
        }
    return results


def main(argv=None) -> int:
    root = Path(__file__).resolve().parent.parent / ".batho" / "artifact"
    if not root.exists():
        raise SystemExit(f"no artifact at {root}")
    print("loading artifact graph (IPC shim)…")
    graph = load_graph(root)
    print(f"entities={len(graph.entities)} relationships={len(graph.relationships)} — running detection both ways…")
    results = measure(graph)
    on, off = results[True], results[False]
    print("\n=== ownership coarsening A/B ===")
    print(f"{'metric':<30}{'OFF (legacy)':>16}{'ON (spec-04)':>16}")
    for key, label in [
        ("communities", "community rows"),
        ("wall_seconds", "detection wall seconds"),
        ("fragmented_trees", "fragmented ownership trees"),
        ("multi_member_trees", "multi-member trees"),
        ("singletons_lt3", "singletons (<3 entities)"),
    ]:
        print(f"{label:<30}{off[key]:>16}{on[key]:>16}")
    print(f"{'largest leaf sizes':<30}{str(off['largest'])[:14]:>16}{str(on['largest'])[:14]:>16}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
