"""ARCH-COMP-003 regression: SQLite-era relationship repair is removed."""

from __future__ import annotations

from unittest.mock import MagicMock

from batho.modules.integrity.models import Issue, Severity
from batho.modules.integrity.repairers.graph_repairer import GraphRepairer


def test_arch_comp_003_repair_invalid_relationship_removed():
    assert not hasattr(GraphRepairer, "repair_invalid_relationship")

    db = MagicMock()
    issue = Issue(
        type="invalid_relationship",
        severity=Severity.ERROR,
        identifier={
            "source_id": "ent|a.py::src",
            "target_id": "ent|b.py::tgt",
            "relation_type": "CALLS",
            "run_id": 1,
        },
        description="invalid relationship",
        repair_strategy="delete_invalid_relationship",
    )

    result = GraphRepairer(db).repair(issue)

    assert result.success is False
    assert result.error is not None
    assert "Unknown or unhandled repair strategy" in result.error
    assert db.method_calls == []
