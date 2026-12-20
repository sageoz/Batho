"""ARCH-ORCH-004 regression: attempts view is valid and returns its payload."""

from __future__ import annotations

import json
from pathlib import Path

from batho.modules.agent_layer import ATTEMPT_OP
from batho.modules.agent_layer.journal import append_journal_entries
from batho.orchestrator.build import BuildOptions, run_build
from batho.orchestrator.export import VALID_VIEWS, ExportOptions, run_export


def test_arch_orch_004_export_attempts_view(tmp_path: Path):
    assert "attempts" in VALID_VIEWS

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text(
        "def hello():\n    return 1\n", encoding="utf-8"
    )
    build = run_build(BuildOptions(root=repo))
    assert build.success, build.warnings

    append_journal_entries(
        repo,
        [
            {
                "op": ATTEMPT_OP,
                "payload": {
                    "attempt_id": "att-1",
                    "iteration": 1,
                    "eval": {"val_bpb": 1.25},
                    "decision": {"status": "accepted"},
                },
                "member_digest": "",
                "member_ids": [],
                "source_file": "test",
            }
        ],
    )

    out = tmp_path / "attempts.json"
    result = run_export(
        ExportOptions(root=repo, view="attempts", pack=False, output=out)
    )

    assert result.success, result.errors
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["schema"] == "batho.refine_attempts.v1"
    assert data["count"] == 1
    assert data["attempts"][0]["attempt_id"] == "att-1"
    assert data["summary"]["recorded"] == 1
    assert data["summary"]["best"]["val_bpb"] == 1.25
