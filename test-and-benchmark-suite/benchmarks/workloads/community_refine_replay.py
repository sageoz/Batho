"""benchmarks/workloads/community_refine_replay.py — refinement replay cost.

Exercises the journal replay pass (``replay_refinements``) on a synthetic
community partition with merge and label decisions, repeated to report
p50/p95 duration in milliseconds. The budget metric is ``p95_ms``.
"""

from __future__ import annotations

import argparse
import copy
import json
import statistics
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

N_COMMUNITIES = 120
MEMBERS_PER_COMMUNITY = 4
MERGED_GROUPS = 30


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(len(ordered) * 0.95 + 0.9999) - 1)
    return ordered[index]


def build_workload() -> tuple[list[dict], list[dict]]:
    from batho.modules.graph.community_decisions import compute_member_digest

    rows: list[dict] = []
    for cid in range(N_COMMUNITIES):
        members = [f"c{cid:03d}_e{j}" for j in range(MEMBERS_PER_COMMUNITY)]
        rows.append(
            {
                "community_id": cid,
                "name": f"comm{cid}",
                "parent_id": None,
                "level": 0,
                "member_entity_ids": sorted(members),
                "entity_count": len(members),
                "absorbed_into": None,
                "heuristic_label": f"comm{cid}",
            }
        )

    def _entry(op: str, members: list[str], payload: dict) -> dict:
        sorted_members = sorted(members)
        return {
            "schema": "batho.agent_journal.v1",
            "op": op,
            "payload": payload,
            "member_digest": compute_member_digest(sorted_members),
            "member_ids": sorted_members,
            "source_file": "bench.json",
        }

    journal: list[dict] = []
    for group in range(MERGED_GROUPS):
        left = rows[group * 2]["member_entity_ids"]
        right = rows[group * 2 + 1]["member_entity_ids"]
        merged = sorted(left + right)
        journal.append(_entry("merge", merged, {"evidence": ["bench"]}))
    for group in range(MERGED_GROUPS):
        left = rows[group * 2]["member_entity_ids"]
        right = rows[group * 2 + 1]["member_entity_ids"]
        journal.append(
            _entry(
                "label",
                sorted(left + right),
                {"name": f"MergedGroup{group}", "confidence": "high"},
            )
        )
    for cid in range(MERGED_GROUPS * 2, N_COMMUNITIES):
        journal.append(
            _entry(
                "label",
                rows[cid]["member_entity_ids"],
                {"name": f"Labeled{cid}", "confidence": "high"},
            )
        )
    return rows, journal


def measure(repeats: int) -> dict:
    from batho.modules.graph.community_replay import replay_refinements

    rows, journal = build_workload()
    samples: list[float] = []
    replayed = 0
    for _ in range(max(1, repeats)):
        fresh_rows = copy.deepcopy(rows)
        fresh_journal = copy.deepcopy(journal)
        started = time.monotonic()
        report = replay_refinements(fresh_rows, fresh_journal, graph=None)
        samples.append(round((time.monotonic() - started) * 1000, 2))
        replayed = int(report["counts"].get("replayed", 0))
        if replayed <= 0:
            return {"error": 1.0, "p95_ms": 0.0, "replayed": float(replayed)}
    ordered = sorted(samples)
    return {
        "p50_ms": float(statistics.median(ordered)),
        "p95_ms": float(_p95(samples)),
        "min_ms": float(ordered[0]),
        "max_ms": float(ordered[-1]),
        "replayed": float(replayed),
        "journal_entries": float(len(journal)),
        "communities": float(len(rows)),
        "samples": samples,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    result = measure(args.repeats)
    payload = json.dumps(result, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if "error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
