"""tests/integration/cli/test_cli_communities_apply.py — behaviour-split from tests/integration/cli/test_cli_communities_apply.py."""

from __future__ import annotations

import argparse

import json

import shutil

from pathlib import Path

import pytest

from batho.modules.graph.community_decisions import (
    SCHEMA_ID,
    compute_member_digest,
)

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
    "src/extra.py": (
        "def audit_log(m):\n"
        "    return m\n"
        "\n"
        "def audit_warn(m):\n"
        "    return audit_log(m)\n"
        "\n"
        "def audit_info(m):\n"
        "    return audit_log(m)\n"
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

def run_communities_apply(root, **kwargs):
    from batho.orchestrator.communities_apply import (
        CommunitiesApplyOptions,
    )
    from batho.orchestrator.communities_apply import (
        run_communities_apply as _service_apply,
    )

    return _service_apply(CommunitiesApplyOptions(root=Path(root), **kwargs))

def _run_cli(args: list[str]):
    from batho.cli.communities import cmd_communities, register_communities_parser

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="communities_command", required=True)
    register_communities_parser(sub)
    ns = parser.parse_args(args)
    return cmd_communities(ns)

@pytest.fixture(scope="module")
def built_repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("apply_repo")
    (root / "batho.yaml").write_text(
        "paths:\n  artifact_dir: .batho/artifact\n", encoding="utf-8"
    )
    for name, content in FIXTURE_FILES.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    from batho.orchestrator.build import BuildOptions, run_build

    res = run_build(BuildOptions(root=root))
    assert res.success, f"fixture build failed: {res.warnings}"
    return root

def _bundle_hash(root: Path) -> str:
    from batho.modules.enrich.community_review import (
        build_community_review_bundle,
    )

    summary = build_community_review_bundle(root)
    assert summary is not None, "review bundle missing — build fixture first"
    return summary["bundle_hash"]

def _write_decisions(root: Path, name: str, payload: dict) -> Path:
    path = root / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path

def _label_decisions(root: Path, name: str = "labels.json") -> Path:
    return _write_decisions(
        root,
        name,
        {
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": _bundle_hash(root),
            "labels": [{"community_id": 0, "name": "Auth Core", "confidence": "high"}],
        },
    )

def _default_decisions_path(root: Path) -> Path:
    return root / ".batho" / "agent" / "decisions" / "decisions.json"

def _live_targets(root: Path, count: int) -> list[dict]:
    """Distinct live (non-absorbed) rows in deterministic order — leaves
    with the most members first, then interior rows. Robust to earlier
    tests having labeled/split the shared fixture repo."""
    from batho.mcp.community_summaries import load_communities

    rows = load_communities(root / ".batho" / "artifact")
    live = [r for r in rows if r.get("absorbed_into") is None]
    has_children = {r.get("parent_id") for r in live if r.get("parent_id") is not None}
    leaves = sorted(
        (r for r in live if r.get("community_id") not in has_children),
        key=lambda r: (
            -(len(r.get("member_entity_ids") or [])),
            r.get("community_id", 0),
        ),
    )
    interiors = sorted(
        (r for r in live if r.get("community_id") in has_children),
        key=lambda r: r.get("community_id", 0),
    )
    targets = leaves + interiors
    assert len(targets) >= count, f"fixture needs >= {count} live rows"
    return targets[:count]

def _label_entry(root: Path, row: dict, name: str) -> dict:
    """v2 label entry anchored to the row's CURRENT membership."""
    return {
        "community_id": row["community_id"],
        "name": name,
        "member_digest": compute_member_digest(row.get("member_entity_ids") or []),
    }

def _write_canonical(root: Path, entries: list[dict]) -> Path:
    path = _default_decisions_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema": "batho.community_decisions.v2", "labels": entries}),
        encoding="utf-8",
    )
    return path

def _write_fragment(root: Path, name: str, payload: dict) -> Path:
    from batho.modules.agent_layer.decision_fragments import fragments_dir

    fdir = fragments_dir(root)
    fdir.mkdir(parents=True, exist_ok=True)
    path = fdir / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path

class TestJournalOrdering:
    """F1 (c545fdca0022): journal-after-durable-write."""

    def test_ipc_write_failure_leaves_journal_absent(
        self, built_repo: Path, monkeypatch, capsys
    ):
        from batho.modules.agent_layer import journal_path
        from batho.modules.storage.arrow_bundle import writer

        decisions = _label_decisions(built_repo, "f1_fail.json")
        journal = journal_path(built_repo)
        before = journal.read_bytes() if journal.exists() else None

        def _boom(*_a, **_k):
            raise OSError("simulated IPC write failure")

        monkeypatch.setattr(writer, "write_simple_ipc", _boom)
        with pytest.raises(OSError, match="simulated IPC write failure"):
            _run_cli(
                [
                    "communities",
                    "apply",
                    "--root",
                    str(built_repo),
                    str(decisions),
                ]
            )
        after = journal.read_bytes() if journal.exists() else None
        assert (
            after == before
        ), "journal must not record decisions whose artifact write failed"

    def test_success_journals_once_after_artifact_commit(
        self, built_repo: Path, monkeypatch, capsys
    ):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal as journal_mod
        from batho.modules.agent_layer import journal_path

        decisions = _label_decisions(built_repo, "f1_ok.json")
        journal = journal_path(built_repo)
        before = journal.read_text(encoding="utf-8") if journal.exists() else ""

        calls = []
        real_append = journal_mod.append_journal_entries

        def _spy(root_arg, entries):
            # Ordering probe: at append time the artifact MUST already carry
            # the applied label — the commit precedes the journal append.
            rows = load_communities(Path(root_arg) / ".batho" / "artifact")
            assert any(
                r.get("llm_label") == "Auth Core" for r in rows
            ), "journal appended before the artifact was durable"
            calls.append(len(entries))
            return real_append(root_arg, entries)

        monkeypatch.setattr(journal_mod, "append_journal_entries", _spy)
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions),
            ]
        )
        assert rc == 0, capsys.readouterr().out
        assert calls == [1], f"journal must be appended exactly once: {calls}"
        lines = [
            x for x in journal.read_text(encoding="utf-8").splitlines() if x.strip()
        ]
        new_lines = [x for x in lines if x not in before.splitlines()]
        assert len(new_lines) == 1
        record = json.loads(new_lines[0])
        assert record["op"] == "label"
        assert record["payload"]["name"] == "Auth Core"
        assert record["source_file"] == "f1_ok.json"

    def test_journal_append_failure_is_warning_not_failure(
        self, built_repo: Path, monkeypatch, capsys
    ):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal as journal_mod

        decisions = _label_decisions(built_repo, "f1_warn.json")

        def _boom(*_a, **_k):
            raise OSError("simulated journal append failure")

        monkeypatch.setattr(journal_mod, "append_journal_entries", _boom)
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions),
            ]
        )
        assert rc == 0, (
            "journal append failure must not fail the apply: "
            f"{capsys.readouterr().out}"
        )
        rows = load_communities(built_repo / ".batho" / "artifact")
        assert any(
            r.get("llm_label") == "Auth Core" for r in rows
        ), "artifact commit must survive a journal append failure"

    def test_dry_run_writes_no_journal_no_artifact(self, built_repo: Path, capsys):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal_path

        artifact = built_repo / ".batho" / "artifact"
        rows_before = load_communities(artifact)
        journal = journal_path(built_repo)
        journal_before = journal.read_bytes() if journal.exists() else None

        decisions = _write_decisions(
            built_repo,
            "f1_dry.json",
            {
                "schema": SCHEMA_ID,
                "based_on_label_input_hash": _bundle_hash(built_repo),
                "labels": [{"community_id": 1, "name": "Audit Trail"}],
            },
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                "--dry-run",
                str(decisions),
            ]
        )
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert (
            load_communities(artifact) == rows_before
        ), "dry-run must not touch the artifact"
        journal_after = journal.read_bytes() if journal.exists() else None
        assert journal_after == journal_before, "dry-run must not touch the journal"


class TestAllStaleHeadline:
    """F2 (5a086934881e): all-stale v2 apply tells the truth."""

    def test_all_stale_v2_headline_not_already_applied(self, built_repo: Path, capsys):
        from batho.mcp.community_summaries import load_communities

        rows = load_communities(built_repo / ".batho" / "artifact")
        live = [r for r in rows if r.get("absorbed_into") is None]
        target = live[0]
        # A drifted anchor: digest over members the community does not have.
        drifted = compute_member_digest(["definitely", "not", "members"])
        decisions = _write_decisions(
            built_repo,
            "f2_stale.json",
            {
                "schema": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": target["community_id"],
                        "name": "Ghost Label",
                        "member_digest": drifted,
                    }
                ],
            },
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions),
            ]
        )
        out = capsys.readouterr().out
        assert rc == 0, out
        assert (
            "already applied — no-op" not in out
        ), f"all-stale apply must not claim idempotency: {out}"
        assert "nothing applied" in out
        assert "1 stale" in out


class TestRunArtifactFreshness:
    """F3 (8c7c161073b7): persisted community_review refreshed post-apply."""

    def test_persisted_community_review_matches_post_apply_bundle(
        self, built_repo: Path, capsys
    ):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.storage.arrow_bundle.bundle import BathoBundle

        h = _bundle_hash(built_repo)
        rows = load_communities(built_repo / ".batho" / "artifact")
        live = [r for r in rows if r.get("absorbed_into") is None]
        has_children = {
            r.get("parent_id") for r in live if r.get("parent_id") is not None
        }
        leaves = [
            r
            for r in live
            if r.get("community_id") not in has_children
            and len(r.get("member_entity_ids") or []) >= 2
        ]
        assert leaves, "fixture must yield a multi-member leaf community"
        target = max(leaves, key=lambda r: len(r["member_entity_ids"]))
        members = sorted(target["member_entity_ids"])
        half = len(members) // 2
        decisions = _write_decisions(
            built_repo,
            "f3_split.json",
            {
                "schema": SCHEMA_ID,
                "based_on_label_input_hash": h,
                "splits": [
                    {
                        "community_id": target["community_id"],
                        "sub_groups": [members[:half], members[half:]],
                        "evidence": ["test split — distinct member groups"],
                    }
                ],
            },
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                str(decisions),
            ]
        )
        assert rc == 0, capsys.readouterr().out

        on_disk = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert on_disk["bundle_hash"] != h, "split apply must change the bundle hash"
        db = BathoBundle(built_repo)
        run_uuid = db.get_latest_run_id()
        arts = db.get_run_artifacts(db.get_run_internal_id(run_uuid))
        assert arts is not None
        persisted = arts.get("community_review") or {}
        assert (
            persisted.get("bundle_hash") == on_disk["bundle_hash"]
        ), "persisted community_review_json must be refreshed post-apply"
        assert persisted.get("communities") == on_disk["communities"]
        # Other artifact columns survive the column-merge.
        assert arts.get("enrich_profile") is not None


class TestAgentLayoutInit:
    """Handoff (task-07 parity): apply ensures .batho/agent/ exists."""

    def test_apply_recreates_agent_layout(self, built_repo: Path, capsys):
        agent_dir = built_repo / ".batho" / "agent"
        shutil.rmtree(agent_dir, ignore_errors=True)
        decisions = _write_decisions(
            built_repo,
            "f5_layout.json",
            {
                "schema": SCHEMA_ID,
                "based_on_label_input_hash": _bundle_hash(built_repo),
                "labels": [{"community_id": 0, "name": "Auth Core"}],
            },
        )
        rc = _run_cli(
            [
                "communities",
                "apply",
                "--root",
                str(built_repo),
                "--dry-run",
                str(decisions),
            ]
        )
        assert rc == 0, capsys.readouterr().out
        assert (agent_dir / "decisions").is_dir()
        assert (agent_dir / "plugins").is_dir()


class TestHelpText:
    """F4 (108992f7fbfa CLI half): help references the v2-preferred schema."""

    def test_apply_help_prefers_v2(self):
        from batho.cli.communities import register_communities_parser

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="communities_command", required=True)
        register_communities_parser(sub)
        apply_parser = None
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                communities = action.choices.get("communities")
                if communities is None:
                    continue
                for a2 in communities._actions:
                    if isinstance(a2, argparse._SubParsersAction):
                        apply_parser = a2.choices.get("apply")
        assert apply_parser is not None
        assert "batho.community_decisions.v2" in (apply_parser.description or "")
        assert "v1 accepted legacy" in (apply_parser.description or "")
