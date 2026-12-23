"""tests/support/artifacts.py — shared artifact seeding helpers.

Synthetic artifact builders used across CLI/enrich/MCP tests. Builders
write directly through ``BathoBundle`` so unit tests never need a real
extraction run (spec section 4.5).
"""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_bundle.bundle import BathoBundle


def seed_multi_artifact(
    root: Path, n_files: int = 5, ents_per_file: int = 4
) -> BathoBundle:
    """Artifact with N source entities + 1 noise-dir entity + 1 unresolved stub."""
    db = BathoBundle(root)
    internal = db.create_run("r1", root_path=str(root))
    writer = db._writers[internal]
    file_id = 0
    for i in range(n_files):
        file_id += 1
        fp = f"app/f{i}.py"
        db.upsert_file_tracking(
            [
                {
                    "file_path": fp,
                    "content_hash": f"h{i}",
                    "mtime_ns": 1,
                    "inode": None,
                    "size": 10,
                    "is_indexed": True,
                    "last_run_id": "r1",
                }
            ]
        )
        agent_ents, storage_ents = [], []
        for j in range(ents_per_file):
            eid = f"{root}/{fp}::func{j}"
            agent_ents.append(
                {
                    "id": eid,
                    "name": f"func{j}",
                    "type": "FUNCTION",
                    "file": str(root / fp),
                    "start_line": j * 5 + 1,
                    "end_line": j * 5 + 4,
                    "signature": f"def func{j}():",
                    "is_exported": True,
                    "fqn": f"f{i}.func{j}",
                    "metadata": {},
                }
            )
            storage_ents.append(
                {
                    "id": eid,
                    "raw_content": f"def func{j}():\n    pass\n",
                    "syntax_glue": {
                        "leading_whitespace": "",
                        "trailing_whitespace": "",
                    },
                    "ast_node_type": "function_definition",
                    "start_byte": j * 20,
                    "end_byte": j * 20 + 19,
                }
            )
        writer.write_file_artifact(
            file_id,
            agent={"entities": agent_ents},
            storage={"entities": storage_ents},
            rels=[],
            content_hash=f"h{i}",
        )
    # noise-dir file + unresolved stub
    file_id += 1
    db.upsert_file_tracking(
        [
            {
                "file_path": "node_modules/pkg/index.js",
                "content_hash": "hn",
                "mtime_ns": 1,
                "inode": None,
                "size": 10,
                "is_indexed": True,
                "last_run_id": "r1",
            }
        ]
    )
    writer.write_file_artifact(
        file_id,
        agent={
            "entities": [
                {
                    "id": f"{root}/node_modules/pkg/index.js::dep",
                    "name": "dep",
                    "type": "FUNCTION",
                    "file": str(root / "node_modules/pkg/index.js"),
                    "start_line": 1,
                    "end_line": 2,
                    "signature": "function dep()",
                    "is_exported": True,
                    "fqn": "pkg.dep",
                    "metadata": {},
                },
                {
                    "id": "unresolved:foo::bar",
                    "name": "bar",
                    "type": "EXTERNAL_SYMBOL",
                    "file": "",
                    "start_line": 0,
                    "end_line": 0,
                    "signature": None,
                    "is_exported": False,
                    "fqn": "foo.bar",
                    "metadata": {"stub_resolution_state": "pending"},
                },
            ]
        },
        storage={"entities": []},
        rels=[],
        content_hash="hn",
    )
    db.complete_run("r1", entity_count=n_files * ents_per_file + 2, file_count=file_id)
    return db
