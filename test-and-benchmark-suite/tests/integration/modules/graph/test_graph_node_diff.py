"""ARCH-GRAPH-025/026: NodeDiff line shifts + hash-seed deterministic output."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

from batho.modules.graph.diff_engine.node_diff import diff_file_nodes


def _ent(
    eid: str, name: str, line: int, content_hash: str, etype: str = "FUNCTION"
) -> dict:
    return {
        "id": eid,
        "name": name,
        "type": etype,
        "start_line": line,
        "end_line": line + 4,
        "signature": "()",
        "content_hash": content_hash,
    }


def test_line_shift_with_identical_content_hash_is_modified() -> None:
    old = _ent("e1", "func", 1, "samehash")
    new = _ent("e1", "func", 8, "samehash")
    diffs = diff_file_nodes([old], [new], "m.py")
    assert len(diffs) == 1
    d = diffs[0]
    assert d.change_kind == "modified"
    assert d.changed_fields["start_line"] == [1, 8]
    assert d.changed_fields["end_line"] == [5, 12]


def test_hash_seed_does_not_change_node_diff_order_or_rename_pairing() -> None:
    script = """
import json, sys
from batho.modules.graph.diff_engine.node_diff import diff_file_nodes

def ent(eid, name, line=1, h="", etype="FUNCTION"):
    return {"id": eid, "name": name, "type": etype, "start_line": line,
            "end_line": line + 1, "signature": "()", "content_hash": h}

old = [
    ent("m_b", "mod_b", 1, "h1"),
    ent("m_a", "mod_a", 1, "h2"),
    ent("old_b", "gone_b", 1, "samehash"),
    ent("old_a", "gone_a", 1, "samehash"),
    ent("old_c", "gone_c", 1, "otherhash"),
    ent("unresolved:x@1::t", "t", 1, ""),
]
new = [
    ent("m_a", "mod_a", 2, "h2"),
    ent("m_b", "mod_b", 2, "h1"),
    ent("new_d", "fresh_d", 1, "samehash"),
    ent("new_c", "fresh_c", 1, "samehash"),
    ent("unresolved:x@7::t", "t", 7, ""),
]
out = [d.to_dict() for d in diff_file_nodes(old, new, "x.py")]
print(json.dumps(out, sort_keys=True))
"""
    repo = REPO_ROOT
    outputs = []
    for seed in ("0", "1", "2", "12345"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(repo) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(json.loads(proc.stdout))
    assert outputs[0] == outputs[1] == outputs[2] == outputs[3]
    renamed = [d for d in outputs[0] if d["change_kind"] == "renamed"]
    assert [r["changed_fields"]["old_id"] for r in renamed] == [
        "old_a",
        "old_b",
    ]
    assert [r["entity_id"] for r in renamed] == ["new_c", "new_d"]
