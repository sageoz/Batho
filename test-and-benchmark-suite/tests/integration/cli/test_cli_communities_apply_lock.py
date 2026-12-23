"""ARCH-CLI-001: live communities apply must acquire the repository mutation lock."""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

from batho.utils.file_io import InterProcessLock

FIXTURE_FILES: dict[str, str] = {
    "src/auth.py": (
        "def hash_token(t):\n"
        "    return t[::-1]\n"
        "\n"
        "def verify(t):\n"
        "    return hash_token(t) == t\n"
        "\n"
        "def login(t):\n"
        "    return verify(t)\n"
    ),
    "app/billing.py": (
        "def charge(a):\n"
        "    return a * 2\n"
        "\n"
        "def invoice(a):\n"
        "    return charge(a) + 1\n"
        "\n"
        "def refund(a):\n"
        "    return charge(a) - 1\n"
    ),
}


def _run_cli(args: list[str]) -> int:
    from batho.cli.communities import cmd_communities, register_communities_parser

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="communities_command", required=True)
    register_communities_parser(sub)
    return cmd_communities(parser.parse_args(args))


def _built_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for name, content in FIXTURE_FILES.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    from batho.orchestrator.build import BuildOptions, run_build

    res = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert res.success, res.warnings
    return root


def _decisions_for(root: Path) -> Path:
    from batho.mcp.community_summaries import load_communities
    from batho.modules.agent_layer import decisions_dir
    from batho.modules.graph.community_decisions import compute_member_digest

    rows = [
        r
        for r in load_communities(root / ".batho" / "artifact")
        if r.get("absorbed_into") is None
    ]
    assert rows, "fixture build produced no live communities"
    row = rows[0]
    dp = decisions_dir(root) / "decisions.json"
    dp.parent.mkdir(parents=True, exist_ok=True)
    dp.write_text(
        json.dumps(
            {
                "schema": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": row["community_id"],
                        "name": "Locked Label",
                        "member_digest": compute_member_digest(
                            row.get("member_entity_ids") or []
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return dp


def test_communities_apply_refuses_when_lock_held(tmp_path: Path, capsys):
    root = _built_repo(tmp_path)
    dp = _decisions_for(root)
    from batho.mcp.community_summaries import load_communities

    rows_before = load_communities(root / ".batho" / "artifact")
    lock_file = root / ".batho" / "batho.lock"
    ready = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        with InterProcessLock(lock_file):
            ready.set()
            release.wait(timeout=30)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    try:
        assert ready.wait(timeout=30)
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(root),
                str(dp),
            ]
        )
        captured = capsys.readouterr()
        assert rc != 0, "apply must fail while the repository lock is held"
        text = (captured.out + captured.err).lower()
        assert "lock" in text or "already running" in text, text
        rows_after = load_communities(root / ".batho" / "artifact")
        assert rows_after == rows_before, "locked apply mutated communities"
    finally:
        release.set()
        holder.join(timeout=30)
