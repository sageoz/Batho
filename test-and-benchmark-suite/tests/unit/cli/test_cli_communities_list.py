"""Tests for `batho communities list` — flat + --tree rendering.

Pins the live list logic in cli/communities.py: absorbed-row filtering with
the "(N absorbed rows hidden)" note, the --json summary-object payload with
the machine-readable hidden_absorbed count (finding 1b3c54093451), the
--tree orphan note for live rows unreachable from any root (finding
b3967949fa4b), the --tree children-map / sorted-roots / printed-cap
recursion, and flat sorted output with the src= column. Restores coverage
lost when the removed `communities label` feature deleted
tests/cli/test_communities_label.py (finding 4d8035d84b6e).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from tests.integration.cli.test_cli_communities_apply import _run_cli


def _row(
    cid: int,
    name: str | None = None,
    count: int = 5,
    parent: int | None = None,
    level: int = 0,
    absorbed: int | None = None,
    llm_label: str | None = None,
    heuristic: str | None = None,
    source: str | None = None,
    singleton: bool = False,
) -> dict:
    return {
        "community_id": cid,
        "name": name or f"comm-{cid}",
        "entity_count": count,
        "file_count": 1,
        "top_entities": [],
        "description": "",
        "file_paths": [],
        "member_entity_ids": [],
        "is_singleton": singleton,
        "absorbed_into": absorbed,
        "heuristic_label": heuristic,
        "parent_id": parent,
        "level": level,
        "llm_label": llm_label,
        "label_source": source,
        "label_input_hash": None,
        "label_model": None,
    }


def _write_communities_ipc(repo_root: Path, rows: list[dict]) -> None:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

    db = BathoBundle(repo_root)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        db.commit_simple_table("communities", rows, COMMUNITIES_SCHEMA, "r1")




@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


class TestTreeMode:
    def test_tree_renders_parent_child_hierarchy(self, repo: Path, capsys):
        """--tree renders parent/child indentation via parent_id links."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Parent", count=5),
                _row(2, heuristic="ChildA", parent=1, level=1, count=3),
                _row(3, heuristic="ChildB", parent=1, level=1, count=2),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--tree"])
        assert rc == 0
        out = capsys.readouterr().out.splitlines()
        assert out[0].startswith("#1")
        # children render indented under the parent
        assert any(line.startswith("  #2") for line in out)
        assert any(line.startswith("  #3") for line in out)

    def test_tree_roots_and_children_sorted(self, repo: Path, capsys):
        """Roots sort by (-entity_count, community_id); children sort the
        same way under their parent."""
        _write_communities_ipc(
            repo,
            [
                _row(9, heuristic="RootSmall", count=10),
                _row(1, heuristic="RootBig", count=20),
                _row(7, heuristic="ChildSmall", parent=1, level=1, count=2),
                _row(2, heuristic="ChildBig", parent=1, level=1, count=8),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--tree"])
        assert rc == 0
        out = capsys.readouterr().out.splitlines()
        ids_in_order = [int(line.strip().split()[0].lstrip("#")) for line in out]
        assert ids_in_order == [1, 2, 7, 9]

    def test_tree_absorbed_rows_hidden_with_note(self, repo: Path, capsys):
        """Absorbed rows are tombstones (members live in the absorber's
        subtree) — rendering them as live children double-counts."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Parent", count=5),
                _row(2, heuristic="ChildA", parent=1, level=1, count=3),
                # absorbed tombstone that still carries a parent link
                _row(3, heuristic="Absorbed", parent=1, level=1, count=3, absorbed=2),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--tree"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(1 absorbed rows hidden" in out
        assert "#3" not in out
        assert "unreachable" not in out  # no orphans in a clean hierarchy

    def test_tree_orphaned_children_counted_in_note(self, repo: Path, capsys):
        """Children of a hidden absorbed row are unreachable from any root —
        the note must count them (transitively) instead of dropping them
        silently (finding b3967949fa4b)."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Root", count=9),
                # absorbed tombstone that still has live children below it —
                # unreachable through current guarded paths, but the viewer
                # must stay robust to legacy/regressed artifacts
                _row(2, heuristic="Absorbed", parent=1, level=1, count=4, absorbed=1),
                _row(3, heuristic="OrphanA", parent=2, level=2, count=2),
                _row(4, heuristic="OrphanB", parent=3, level=3, count=1),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--tree"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(1 absorbed rows hidden" in out
        # both the direct orphan (3) and its descendant (4) are counted
        assert "(2 live rows unreachable" in out
        assert "#3" not in out
        assert "#4" not in out
        assert "#1" in out

    def test_tree_dangling_parent_counted_as_orphan(self, repo: Path, capsys):
        """A live row whose parent_id points at a nonexistent row is equally
        invisible to the root walk — counted, not silently dropped."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Root", count=5),
                _row(7, heuristic="DanglingChild", parent=99, level=1, count=2),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--tree"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(1 live rows unreachable" in out
        assert "#7" not in out

    def test_tree_top_caps_printed_rows(self, repo: Path, capsys):
        """The printed-cap counts every emitted row — children past the cap
        never render."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Parent", count=5),
                _row(2, heuristic="ChildA", parent=1, level=1, count=3),
                _row(3, heuristic="ChildB", parent=1, level=1, count=2),
                _row(4, heuristic="OtherRoot", count=1),
            ],
        )
        rc = _run_cli(
            [
                "communities",
                "list",
                "--root",
                str(repo),
                "--tree",
                "--top",
                "2",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out.splitlines()
        printed = [line for line in out if line.strip().startswith("#")]
        assert len(printed) == 2
        assert printed[0].startswith("#1")
        assert printed[1].strip().startswith("#2")

    def test_json_output_wraps_rows_with_hidden_absorbed(self, repo: Path, capsys):
        """--json wraps the filtered rows in a summary object —
        hidden_absorbed is the machine-readable tombstone count, so
        consumers can distinguish "no absorbed rows" from "absorbed rows
        hidden" (finding 1b3c54093451)."""
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Live", count=5),
                _row(2, heuristic="Gone", count=3, absorbed=1),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo), "--json"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "absorbed rows hidden" not in out  # human note stays suppressed
        payload = json.loads(out)
        assert payload["hidden_absorbed"] == 1
        assert [r["community_id"] for r in payload["rows"]] == [1]

    def test_json_payload_shape_without_absorbed(self, repo: Path, capsys):
        """Stable payload shape — hidden_absorbed is 0, not absent, when
        nothing was filtered."""
        _write_communities_ipc(repo, [_row(1, heuristic="Live", count=5)])
        rc = _run_cli(["communities", "list", "--root", str(repo), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["hidden_absorbed"] == 0
        assert [r["community_id"] for r in payload["rows"]] == [1]


class TestFlatMode:
    def test_flat_sorted_by_count_then_id(self, repo: Path, capsys):
        _write_communities_ipc(
            repo,
            [
                _row(3, heuristic="Small", count=2),
                _row(1, heuristic="Tie", count=7),
                _row(2, heuristic="Tie", count=7),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo)])
        assert rc == 0
        out = capsys.readouterr().out.splitlines()
        ids_in_order = [int(line.split()[0].lstrip("#")) for line in out]
        assert ids_in_order == [1, 2, 3]

    def test_flat_renders_src_column(self, repo: Path, capsys):
        """Flat rows carry the `src=` column — label_source when present,
        '-' otherwise."""
        _write_communities_ipc(
            repo,
            [
                _row(
                    1,
                    llm_label="Auth Handlers",
                    heuristic="Auth",
                    count=5,
                    source="agent:cli",
                ),
                _row(2, heuristic="Billing", count=3),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo)])
        assert rc == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("#1")
        assert "Auth Handlers" in lines[0]  # llm_label wins display
        assert "src=agent:cli" in lines[0]
        assert lines[1].startswith("#2")
        assert "Billing" in lines[1]
        assert "src=-" in lines[1]
        assert "parent=-" in lines[1]

    def test_flat_shows_parent_link(self, repo: Path, capsys):
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Parent", count=5),
                _row(2, heuristic="Child", parent=1, level=1, count=6),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo)])
        assert rc == 0
        lines = capsys.readouterr().out.splitlines()
        child_line = next(line for line in lines if line.startswith("#2"))
        assert "parent=1" in child_line
        assert "L1" in child_line

    def test_flat_top_cap(self, repo: Path, capsys):
        _write_communities_ipc(
            repo, [_row(i, heuristic=f"C{i}", count=10 - i) for i in range(1, 6)]
        )
        rc = _run_cli(
            [
                "communities",
                "list",
                "--root",
                str(repo),
                "--top",
                "3",
            ]
        )
        assert rc == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 3
        assert [line.split()[0] for line in lines] == ["#1", "#2", "#3"]

    def test_flat_absorbed_rows_hidden_with_note(self, repo: Path, capsys):
        _write_communities_ipc(
            repo,
            [
                _row(1, heuristic="Live", count=5),
                _row(2, heuristic="Gone", count=4, absorbed=1),
                _row(3, heuristic="AlsoGone", count=4, absorbed=1),
            ],
        )
        rc = _run_cli(["communities", "list", "--root", str(repo)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(2 absorbed rows hidden" in out
        assert "#2" not in out
        assert "#3" not in out
        assert "#1" in out

    def test_no_communities_file(self, repo: Path, capsys):
        """Missing artifact → friendly no-op, rc 0."""
        rc = _run_cli(["communities", "list", "--root", str(repo)])
        assert rc == 0
        assert "no communities.ipc" in capsys.readouterr().out
