"""ARCH-COMP-009: GraphRepairer honors configured paths.bsg_dir."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from batho.modules.integrity.models import Issue, Severity
from batho.modules.integrity.repairers.graph_repairer import GraphRepairer
from batho.modules.storage.arrow_store import BsgScratchStore
from batho.modules.storage.arrow_store.compaction import read_ipc


def test_graph_repairer_uses_configured_bsg_dir(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "batho.yaml").write_text(
        "paths:\n  bsg_dir: .state/bsg\n", encoding="utf-8"
    )

    store = BsgScratchStore(
        run_uuid="run-1",
        batho_dir=root / ".state",
        run_internal_id=1,
    )
    keys = store.bulk_get_or_create_entity_keys(["eid:src", "eid:tgt"])
    store.append_entities(
        [
            (
                keys["eid:src"],
                1,
                "SrcFunc",
                "FUNCTION",
                None,
                "src/a.py",
                1,
                None,
                False,
            ),
            (keys["eid:tgt"], 1, "TgtClass", "CLASS", None, "src/b.py", 5, None, False),
        ]
    )
    store.append_dangling([(keys["eid:src"], "TgtClass", "CALLS", 1)])
    store.compact()
    assert (root / ".state" / "bsg" / "current" / "dangling.ipc").exists()
    assert not (root / ".batho" / "bsg").exists()

    db = MagicMock()
    db._repo_root = root
    issue = Issue(
        type="resolvable_dangling_reference",
        severity=Severity.WARNING,
        table="dangling_references",
        identifier={"run_id": 1},
        description="Dangling reference",
        repair_strategy="resolve_dangling",
    )

    res = GraphRepairer(db).repair(issue)

    assert res.success is True
    assert res.rows_affected == 1
    assert len(read_ipc(root / ".state" / "bsg" / "current" / "dangling.ipc")) == 0
