"""Graph Repairer."""

from __future__ import annotations

from typing import Any

from ..models import Issue, RepairResult


class GraphRepairer:
    """Repairer for hypergraph synchronization and dangling reference issues."""

    def __init__(self, db: Any):
        self.db = db

    def repair(self, issue: Issue) -> RepairResult:
        """Dispatch to appropriate repair strategy."""
        if issue.repair_strategy == "resolve_dangling":
            return self.repair_dangling(issue)
        return RepairResult(
            issue=issue,
            success=False,
            error=f"Unknown or unhandled repair strategy: {issue.repair_strategy}",
        )

    def repair_dangling(self, issue: Issue) -> RepairResult:
        """Resolve dangling references via the shared Arrow current/ store."""
        try:
            from batho.modules.storage.arrow_bundle.paths import bsg_current_dir
            from batho.modules.storage.arrow_store.store import BsgScratchStore

            current_dir = bsg_current_dir(self.db._repo_root)
            if not current_dir.exists():
                return RepairResult(issue=issue, success=True, rows_affected=0)
            store = BsgScratchStore.from_run_dir(current_dir, run_internal_id=0)
            resolved_count = store.resolve_dangling(self.db)
            return RepairResult(issue=issue, success=True, rows_affected=resolved_count)
        except Exception as e:
            return RepairResult(issue=issue, success=False, error=str(e))
