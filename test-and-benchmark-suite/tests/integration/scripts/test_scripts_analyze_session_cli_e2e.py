"""End-to-end subprocess coverage for scripts/analyze_session.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

ANALYZE_SCRIPT = REPO_ROOT / "scripts" / "analyze_session.py"


def _session_export() -> dict:
    return {
        "id": "sess-e2e",
        "title": "E2E Session",
        "backend_type": "devin",
        "model": "test-model",
        "agent_mode": "act",
        "created_at": 1_700_000_000_000,
        "message_nodes": [
            {
                "node_id": "n1",
                "created_at": 1_700_000_000_000,
                "chat_message": {
                    "role": "user",
                    "message_id": "m1",
                    "metadata": {"is_user_input": True},
                    "content": "fix the bug",
                },
            },
            {
                "node_id": "n2",
                "created_at": 1_700_000_001_000,
                "chat_message": {
                    "role": "assistant",
                    "message_id": "m2",
                    "metadata": {
                        "metrics": {"input_tokens": 10, "output_tokens": 5}
                    },
                    "tool_calls": [{"id": "t1"}],
                },
            },
        ],
        "tool_call_state": [
            {
                "tool_call_id": "t1",
                "tool_call_json": {
                    "toolCallId": "t1",
                    "kind": "read",
                    "rawInput": {"path": "src/main.py"},
                    "_meta": {
                        "cognition.ai/toolName": "mcp__batho__batho_query",
                        "cognition.ai/inferenceToolName": "read",
                    },
                },
                "tool_call_update_json": {"content": [{"content": {"text": "ok"}}]},
            },
            {
                "tool_call_id": "t2",
                "tool_call_json": {
                    "toolCallId": "t2",
                    "kind": "exec",
                    "rawInput": {"command": "rm -rf /tmp/secret"},
                    "_meta": {"cognition.ai/inferenceToolName": "exec"},
                },
                "tool_call_update_json": {
                    "content": [{"content": {"text": "done"}}],
                    "_meta": {"terminal_exit": {"exit_code": 0}},
                },
            },
        ],
    }


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, str(ANALYZE_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def test_analyzer_cli_writes_reports_and_pii_safe_ledger(tmp_path: Path) -> None:
    session = tmp_path / "session.json"
    session.write_text(json.dumps(_session_export()), encoding="utf-8")
    out_dir = tmp_path / "analysis"

    proc = _run(str(session), "--out-dir", str(out_dir))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "=== sess-e2e (full fidelity) ===" in proc.stdout
    assert "Health:" in proc.stdout and "Saved:" in proc.stdout

    jsons = list(out_dir.glob("analysis_sess-e2e_*.json"))
    mds = list(out_dir.glob("analysis_sess-e2e_*.md"))
    assert len(jsons) == 1 and len(mds) == 1
    analysis = json.loads(jsons[0].read_text(encoding="utf-8"))
    assert analysis["schema_version"] == "session-analysis.v1"
    assert analysis["header"]["session_id"] == "sess-e2e"
    assert analysis["kpis"]["_totals"]["total_tool_calls"] == 2
    assert all("command" not in row for row in analysis["tool_ledger"])
    index_lines = (out_dir / "kpi_index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(index_lines) == 1
    assert json.loads(index_lines[0])["session_id"] == "sess-e2e"
    assert "Session Analysis Report: E2E Session" in mds[0].read_text(encoding="utf-8")

    # --include-commands keeps shell text and --no-save writes nothing
    proc2 = _run(
        str(session),
        "--out-dir",
        str(tmp_path / "analysis2"),
        "--include-commands",
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    analysis2 = json.loads(
        next((tmp_path / "analysis2").glob("analysis_sess-e2e_*.json")).read_text(
            encoding="utf-8"
        )
    )
    commands = [row.get("command") for row in analysis2["tool_ledger"] if "command" in row]
    assert commands == ["rm -rf /tmp/secret"]

    out_dir3 = tmp_path / "analysis3"
    proc3 = _run(str(session), "--out-dir", str(out_dir3), "--no-save")
    assert proc3.returncode == 0
    assert not out_dir3.exists()


def test_analyzer_cli_missing_input_returns_error(tmp_path: Path) -> None:
    proc = _run(str(tmp_path / "missing.json"))
    assert proc.returncode == 2
    assert "not found" in proc.stderr
