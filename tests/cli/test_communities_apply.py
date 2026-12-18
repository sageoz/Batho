"""CLI-side tests for `batho communities apply` (task-05 findings).

F1 (c545fdca0022): the refinement journal is appended only AFTER the
communities.ipc artifact commit — a write/rename failure must leave the
journal absent/unchanged, and an append failure after the commit is a
logged warning, never a run failure.
F2 (5a086934881e): an all-stale v2 apply must not claim "already applied".
F3 (8c7c161073b7): the persisted community_review run artifact is refreshed
post-apply (preferred fix — not the documented fallback).
F4 (108992f7fbfa CLI half): apply help references the v2-preferred schema.
"""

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
    return _write_decisions(root, name, {
        "schema": SCHEMA_ID,
        "based_on_label_input_hash": _bundle_hash(root),
        "labels": [{"community_id": 0, "name": "Auth Core",
                    "confidence": "high"}],
    })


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
            _run_cli([
                "communities", "apply", "--root", str(built_repo),
                str(decisions),
            ])
        after = journal.read_bytes() if journal.exists() else None
        assert after == before, (
            "journal must not record decisions whose artifact write failed"
        )

    def test_success_journals_once_after_artifact_commit(
        self, built_repo: Path, monkeypatch, capsys
    ):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal_path
        from batho.modules.agent_layer import journal as journal_mod

        decisions = _label_decisions(built_repo, "f1_ok.json")
        journal = journal_path(built_repo)
        before = (
            journal.read_text(encoding="utf-8") if journal.exists() else ""
        )

        calls = []
        real_append = journal_mod.append_journal_entries

        def _spy(root_arg, entries):
            # Ordering probe: at append time the artifact MUST already carry
            # the applied label — the commit precedes the journal append.
            rows = load_communities(
                Path(root_arg) / ".batho" / "artifact"
            )
            assert any(r.get("llm_label") == "Auth Core" for r in rows), (
                "journal appended before the artifact was durable"
            )
            calls.append(len(entries))
            return real_append(root_arg, entries)

        monkeypatch.setattr(journal_mod, "append_journal_entries", _spy)
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions),
        ])
        assert rc == 0, capsys.readouterr().out
        assert calls == [1], f"journal must be appended exactly once: {calls}"
        lines = [
            x for x in journal.read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        new_lines = [
            x for x in lines if x not in before.splitlines()
        ]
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
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions),
        ])
        assert rc == 0, (
            "journal append failure must not fail the apply: "
            f"{capsys.readouterr().out}"
        )
        rows = load_communities(built_repo / ".batho" / "artifact")
        assert any(r.get("llm_label") == "Auth Core" for r in rows), (
            "artifact commit must survive a journal append failure"
        )

    def test_dry_run_writes_no_journal_no_artifact(
        self, built_repo: Path, capsys
    ):
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal_path

        artifact = built_repo / ".batho" / "artifact"
        rows_before = load_communities(artifact)
        journal = journal_path(built_repo)
        journal_before = journal.read_bytes() if journal.exists() else None

        decisions = _write_decisions(built_repo, "f1_dry.json", {
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": _bundle_hash(built_repo),
            "labels": [{"community_id": 1, "name": "Audit Trail"}],
        })
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            "--dry-run", str(decisions),
        ])
        assert rc == 0
        assert "dry-run" in capsys.readouterr().out
        assert load_communities(artifact) == rows_before, (
            "dry-run must not touch the artifact"
        )
        journal_after = journal.read_bytes() if journal.exists() else None
        assert journal_after == journal_before, (
            "dry-run must not touch the journal"
        )


class TestAllStaleHeadline:
    """F2 (5a086934881e): all-stale v2 apply tells the truth."""

    def test_all_stale_v2_headline_not_already_applied(
        self, built_repo: Path, capsys
    ):
        from batho.mcp.community_summaries import load_communities

        rows = load_communities(built_repo / ".batho" / "artifact")
        live = [r for r in rows if r.get("absorbed_into") is None]
        target = live[0]
        # A drifted anchor: digest over members the community does not have.
        drifted = compute_member_digest(["definitely", "not", "members"])
        decisions = _write_decisions(built_repo, "f2_stale.json", {
            "schema": "batho.community_decisions.v2",
            "labels": [{
                "community_id": target["community_id"],
                "name": "Ghost Label",
                "member_digest": drifted,
            }],
        })
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions),
        ])
        out = capsys.readouterr().out
        assert rc == 0, out
        assert "already applied — no-op" not in out, (
            f"all-stale apply must not claim idempotency: {out}"
        )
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
            r for r in live
            if r.get("community_id") not in has_children
            and len(r.get("member_entity_ids") or []) >= 2
        ]
        assert leaves, "fixture must yield a multi-member leaf community"
        target = max(leaves, key=lambda r: len(r["member_entity_ids"]))
        members = sorted(target["member_entity_ids"])
        half = len(members) // 2
        decisions = _write_decisions(built_repo, "f3_split.json", {
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": h,
            "splits": [{
                "community_id": target["community_id"],
                "sub_groups": [members[:half], members[half:]],
                "evidence": ["test split — distinct member groups"],
            }],
        })
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            str(decisions),
        ])
        assert rc == 0, capsys.readouterr().out

        on_disk = json.loads(
            (built_repo / ".batho" / "review" / "stats.json").read_text()
        )
        assert on_disk["bundle_hash"] != h, (
            "split apply must change the bundle hash"
        )
        db = BathoBundle(built_repo)
        run_uuid = db.get_latest_run_id()
        arts = db.get_run_artifacts(db.get_run_internal_id(run_uuid))
        assert arts is not None
        persisted = arts.get("community_review") or {}
        assert persisted.get("bundle_hash") == on_disk["bundle_hash"], (
            "persisted community_review_json must be refreshed post-apply"
        )
        assert persisted.get("communities") == on_disk["communities"]
        # Other artifact columns survive the column-merge.
        assert arts.get("enrich_profile") is not None


class TestAgentLayoutInit:
    """Handoff (task-07 parity): apply ensures .batho/agent/ exists."""

    def test_apply_recreates_agent_layout(self, built_repo: Path, capsys):
        agent_dir = built_repo / ".batho" / "agent"
        shutil.rmtree(agent_dir, ignore_errors=True)
        decisions = _write_decisions(built_repo, "f5_layout.json", {
            "schema": SCHEMA_ID,
            "based_on_label_input_hash": _bundle_hash(built_repo),
            "labels": [{"community_id": 0, "name": "Auth Core"}],
        })
        rc = _run_cli([
            "communities", "apply", "--root", str(built_repo),
            "--dry-run", str(decisions),
        ])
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


# ----------------------------------------------------------------------
# task-25 F5: decision fragments (canonical + fragments merged fail-closed)
# ----------------------------------------------------------------------


def _default_decisions_path(root: Path) -> Path:
    return root / ".batho" / "agent" / "decisions" / "decisions.json"


def _live_targets(root: Path, count: int) -> list[dict]:
    """Distinct live (non-absorbed) rows in deterministic order — leaves
    with the most members first, then interior rows. Robust to earlier
    tests having labeled/split the shared fixture repo."""
    from batho.mcp.community_summaries import load_communities

    rows = load_communities(root / ".batho" / "artifact")
    live = [r for r in rows if r.get("absorbed_into") is None]
    has_children = {
        r.get("parent_id") for r in live if r.get("parent_id") is not None
    }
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
        "member_digest": compute_member_digest(
            row.get("member_entity_ids") or []
        ),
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


class TestDecisionFragments:
    """task-25 F5: fragments merge into the canonical document at apply
    time — fail-closed on duplicate identity, deterministic order, archived
    after a successful live apply."""

    @pytest.fixture()
    def fragment_repo(self, built_repo: Path) -> Path:
        """Fresh decisions state per test: no canonical file, no fragments
        (the shared built_repo artifact itself is untouched)."""
        decisions_root = built_repo / ".batho" / "agent" / "decisions"
        shutil.rmtree(decisions_root / "fragments", ignore_errors=True)
        (decisions_root / "decisions.json").unlink(missing_ok=True)
        return built_repo

    def test_canonical_plus_fragments_merged(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_frag1, t_frag2 = _live_targets(root, 3)

        _write_canonical(root, [_label_entry(root, t_canon, "Canon Label")])
        _write_fragment(root, "labels_01.json", {
            "schema_version": "batho.community_decisions.v2",
            "fragment_of": "decisions.json",
            "labels": [_label_entry(root, t_frag1, "Frag One Label")],
        })
        _write_fragment(root, "labels_02.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, t_frag2, "Frag Two Label")],
        })

        # F1 contract path.
        assert fragments_dir(root) == (
            root / ".batho" / "agent" / "decisions" / "fragments"
        )

        result = run_communities_apply(root)
        assert result["status"] == "applied", result
        assert result["fragments_merged"] == 2

        outcomes = result["stats"]["entry_outcomes"]
        sources = {(o["kind"], o["index"]): o.get("source") for o in outcomes}
        assert sources[("label", 0)] == "decisions.json"
        assert sources[("label", 1)] == "fragments/labels_01.json"
        assert sources[("label", 2)] == "fragments/labels_02.json"

        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[t_canon["community_id"]]["llm_label"] == "Canon Label"
        assert by_id[t_frag1["community_id"]]["llm_label"] == "Frag One Label"
        assert by_id[t_frag2["community_id"]]["llm_label"] == "Frag Two Label"

        # F2.6: fragments archived under applied/<ts>/, never deleted.
        fdir = fragments_dir(root)
        applied_dirs = list((fdir / "applied").iterdir())
        assert len(applied_dirs) == 1
        archived = sorted(p.name for p in applied_dirs[0].iterdir())
        assert archived == ["labels_01.json", "labels_02.json"]
        assert not list(fdir.glob("*.json")), "fragment dir left clean"

    def test_duplicate_identity_aborts(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        rows_before = load_communities(root / ".batho" / "artifact")

        _write_canonical(root, [_label_entry(root, target, "Dup Label")])
        _write_fragment(root, "labels_01.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, target, "Dup Label")],
        })

        result = run_communities_apply(root)
        assert result["status"] == "rejected"
        assert result["fragments_merged"] == 1
        matching = [
            e
            for e in result["errors"]
            if "decisions.json" in e and "fragments/labels_01.json" in e
        ]
        assert matching, f"error must name BOTH sources: {result['errors']}"
        assert (
            f"label(community_id={target['community_id']}, name='Dup Label')"
            in matching[0]
        )

        # Fail-closed: no writes, no archive.
        assert load_communities(root / ".batho" / "artifact") == rows_before
        assert (fragments_dir(root) / "labels_01.json").exists()
        assert not (fragments_dir(root) / "applied").exists()

    def test_fragment_only_applies(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        _write_fragment(root, "labels_only.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, target, "Frag Only Label")],
        })
        assert not _default_decisions_path(root).exists()

        result = run_communities_apply(root)
        assert result["status"] == "applied", result
        assert result["fragments_merged"] == 1
        outcomes = result["stats"]["entry_outcomes"]
        assert outcomes[0]["source"] == "fragments/labels_only.json"

        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[target["community_id"]]["llm_label"] == "Frag Only Label"
        fdir = fragments_dir(root)
        assert not list(fdir.glob("*.json"))
        assert (fdir / "applied").is_dir()

    def test_invalid_entry_names_fragment(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        target = _live_targets(root, 1)[0]
        _write_fragment(root, "bad.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [
                _label_entry(root, target, "Good Entry"),
                {"community_id": target["community_id"]},  # missing name
            ],
        })

        result = run_communities_apply(root)
        assert result["status"] == "invalid_decisions"
        error = result["error"]
        assert "fragments/bad.json" in error, error
        assert "labels[1]" in error, error

        # Nothing applied, nothing archived.
        assert (fragments_dir(root) / "bad.json").exists()
        assert not (fragments_dir(root) / "applied").exists()

    def test_reapply_idempotent(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_frag = _live_targets(root, 2)
        _write_canonical(root, [_label_entry(root, t_canon, "Idem Canon")])
        _write_fragment(root, "labels_idem.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, t_frag, "Idem Frag")],
        })

        first = run_communities_apply(root)
        assert first["status"] == "applied", first
        assert first["fragments_merged"] == 1
        fdir = fragments_dir(root)
        assert not list(fdir.glob("*.json")), "fragments archived after apply"

        second = run_communities_apply(root)
        assert second["status"] == "noop", second
        assert second["fragments_merged"] == 0, "archived fragments re-read"
        outcomes = second["stats"]["entry_outcomes"]
        assert [o["outcome"] for o in outcomes] == ["already_applied"]
        assert second["stats"]["already_applied"] == 1
        assert not list(fdir.glob("*.json"))

    def test_dry_run_reports_counts(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.mcp.community_summaries import load_communities
        from batho.modules.agent_layer import journal_path
        from batho.modules.agent_layer.decision_fragments import fragments_dir

        root = fragment_repo
        t_canon, t_f1, t_f2 = _live_targets(root, 3)
        _write_canonical(root, [_label_entry(root, t_canon, "Dry Canon")])
        _write_fragment(root, "labels_01.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, t_f1, "Dry Frag One")],
        })
        _write_fragment(root, "labels_02.json", {
            "schema_version": "batho.community_decisions.v2",
            "labels": [_label_entry(root, t_f2, "Dry Frag Two")],
        })

        artifact = root / ".batho" / "artifact"
        rows_before = load_communities(artifact)
        journal = journal_path(root)
        journal_before = journal.read_bytes() if journal.exists() else None

        result = run_communities_apply(root, dry_run=True)
        assert result["status"] == "dry_run"
        assert result["fragments_merged"] == 2
        assert result["fragment_counts"] == {
            "fragments/labels_01.json": 1,
            "fragments/labels_02.json": 1,
        }
        assert result["fragment_conflicts"] == []

        # No writes, no archive.
        assert load_communities(artifact) == rows_before
        journal_after = journal.read_bytes() if journal.exists() else None
        assert journal_after == journal_before
        fdir = fragments_dir(root)
        assert len(list(fdir.glob("*.json"))) == 2
        assert not (fdir / "applied").exists()

    def test_no_fragments_unchanged(self, fragment_repo: Path):
        from batho.cli.communities import run_communities_apply
        from batho.mcp.community_summaries import load_communities

        root = fragment_repo
        # No canonical + no fragments ⇒ today's no_decisions_file shape.
        result = run_communities_apply(root)
        assert result == {
            "status": "no_decisions_file",
            "decisions_path": str(_default_decisions_path(root)),
            "fragments_merged": 0,
        }

        target = _live_targets(root, 1)[0]
        _write_canonical(root, [_label_entry(root, target, "Legacy Label")])
        result = run_communities_apply(root)
        assert result["status"] == "applied"
        assert result["fragments_merged"] == 0
        outcomes = result["stats"]["entry_outcomes"]
        assert all("source" not in o for o in outcomes), (
            "no-fragment outcomes must stay byte-identical (no source key)"
        )
        rows = load_communities(root / ".batho" / "artifact")
        by_id = {r["community_id"]: r for r in rows}
        assert by_id[target["community_id"]]["llm_label"] == "Legacy Label"
        # A fragment-free apply does not create the fragments dir.
        assert not (root / ".batho" / "agent" / "decisions" / "fragments").exists()


def test_merged_document_deterministic():
    """task-25 F5.6: same fragments ⇒ byte-identical merged document,
    regardless of the order the caller passes them in."""
    from batho.modules.agent_layer.decision_fragments import merge_decisions

    canonical = {
        "schema": "batho.community_decisions.v2",
        "labels": [
            {"community_id": 1, "name": "A", "member_digest": "0123456789abcdef"}
        ],
    }
    frag_a = ("fragments/labels_01.json", {
        "schema_version": "batho.community_decisions.v2",
        "labels": [
            {"community_id": 2, "name": "B", "member_digest": "0123456789abcdef"}
        ],
    })
    frag_b = ("fragments/labels_02.json", {
        "schema_version": "batho.community_decisions.v2",
        "merges": [{
            "into": 2,
            "members": [3],
            "evidence": ["shared file affinity"],
            "member_digests": ["0123456789abcdef"],
        }],
    })

    unsorted_input = merge_decisions(canonical, [frag_b, frag_a])
    sorted_input = merge_decisions(canonical, [frag_a, frag_b])
    assert json.dumps(unsorted_input[0], sort_keys=True) == json.dumps(
        sorted_input[0], sort_keys=True
    )
    assert unsorted_input[1] == sorted_input[1]
    assert unsorted_input[2] == sorted_input[2] == []
    # Canonical entries first, then fragments in sorted-filename order.
    assert [e["name"] for e in unsorted_input[0]["labels"]] == ["A", "B"]
    assert unsorted_input[1] == {
        ("label", 0): "decisions.json",
        ("label", 1): "fragments/labels_01.json",
        ("merge", 0): "fragments/labels_02.json",
    }
