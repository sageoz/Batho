"""tests/orchestrator/test_refine_loop.py

End-to-end tests for the supervised refinement loop (val_bpb spec
EX-*/PB-*/PL-3): baseline anchoring, candidate detection, isolated
scratch evaluation (live artifact untouched in shadow), the acceptance
predicate rejecting a quarantine flood, RB-1 discard flips, the CF-3
apply gate, and `plugin_apply` journaling in the applier.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.agent_layer import (
    APPLY_PUBLISHED_OP,
    ATTEMPT_OP,
    PLUGIN_APPLY_OP,
)
from batho.modules.agent_layer.journal import read_journal
from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.orchestrator.refine_loop import (
    RefineLoopOptions,
    _hash_text,
    detect_pending_candidates,
    run_refine_trial,
)


def _entity(eid: str, name: str, etype: str = "FUNCTION") -> dict:
    return {
        "id": eid,
        "name": name,
        "type": etype,
        "file": str(_ROOT_HOLDER["root"] / "app/x.py"),
        "start_line": 1,
        "end_line": 3,
        "signature": f"def {name}():",
        "is_exported": True,
        "fqn": f"x.{name}",
        "metadata": {},
    }


_ROOT_HOLDER: dict[str, Path] = {"root": Path(".")}


def _seed_artifact(root: Path, run_uuid: str = "r1") -> BathoBundle:
    """One-file artifact: 3 normal entities + 3 internal unresolved stubs.

    The stubs make the quarantine-flood probe meaningful end to end:
    quarantining them regresses the protected `hidden` axis (no
    dependency-manager token in their ids ⇒ internal, VB-4).
    """
    _ROOT_HOLDER["root"] = root
    db = BathoBundle(root)
    internal = db.create_run(run_uuid, root_path=str(root))
    db.upsert_file_tracking(
        [
            {
                "file_path": "app/x.py",
                "content_hash": "hash_x",
                "mtime_ns": 1,
                "inode": None,
                "size": 50,
                "is_indexed": True,
                "last_run_uuid": run_uuid,
            }
        ]
    )
    entities = [
        _entity(f"{root}/app/x.py::foo", "foo"),
        _entity(f"{root}/app/x.py::bar", "bar"),
        _entity(f"{root}/app/x.py::baz", "baz"),
        _entity(f"unresolved:app/x.py::ext_a", "ext_a"),
        _entity(f"unresolved:app/x.py::ext_b", "ext_b"),
        _entity(f"unresolved:app/x.py::ext_c", "ext_c"),
    ]
    writer = db._writers[internal]
    writer.write_file_artifact(
        1,
        agent={"entities": entities},
        storage={
            "entities": [
                {
                    **e,
                    "raw_content": "def x():\n    pass\n",
                    "syntax_glue": {
                        "leading_whitespace": "",
                        "trailing_whitespace": "",
                    },
                    "ast_node_type": "function_definition",
                    "start_byte": 0,
                    "end_byte": 20,
                }
                for e in entities
            ]
        },
        rels=[],
        content_hash="hash_x",
    )
    db.complete_run(run_uuid, entity_count=len(entities), file_count=1)
    return db


def _write_plugin(root: Path, filename: str, body: str) -> Path:
    pdir = root / ".batho" / "agent" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / filename
    path.write_text(body, encoding="utf-8")
    return path


TAXONOMY_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_tax
name: Gen Tax
version: 1.0.0
enabled: true
rules:
  - rule_id: tax-app
    name: tax-app
    description: taxonomy app rule
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ['app/**']
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "trial"
        bsg.domain: app
"""

FLOOD_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_flood
name: Gen Flood
version: 1.0.0
enabled: true
rules:
  - rule_id: quarantine-all
    name: quarantine-all
    description: flood quarantine rule
    severity: warning
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["*"]
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "flood probe"
        bsg.noise: true
        bsg.quarantined: true
"""

# A second valid taxonomy plugin — distinct plugin_id/rule_id (distinct
# content ⇒ distinct hash) so "new file" candidates get real trials.
TAXONOMY_PLUGIN_B = """schema_version: bsg-plugin.v2
plugin_id: gen_tax_b
name: Gen Tax B
version: 1.0.0
enabled: true
rules:
  - rule_id: tax-app-b
    name: tax-app-b
    description: taxonomy app rule b
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ['app/**']
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "trial-b"
        bsg.domain: app
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _seed_artifact(tmp_path)
    return tmp_path


def test_first_trial_records_baseline_and_work_item(repo: Path) -> None:
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "no_proposal"
    assert "baseline recorded" in result.message
    attempts = read_journal(repo)
    assert [e["op"] for e in attempts] == [ATTEMPT_OP]
    payload = attempts[0]["payload"]
    assert payload["decision"]["status"] == "baseline"
    # ruleset hashes anchored (empty list = empty plugin dir is the anchor)
    assert isinstance(payload["proposal"]["files"], list)


def test_shadow_accepted_candidate_leaves_live_artifact_untouched(
    repo: Path,
) -> None:
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    db = BathoBundle(repo)
    runs_before = len(db._reader.get_all_runs() or [])
    db.close()

    _write_plugin(repo, "gen_tax.yaml", TAXONOMY_PLUGIN)
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "accepted", result.message
    assert result.reason.startswith("target_improves")
    assert result.declared_target if hasattr(result, "declared_target") else True
    assert result.details["declared_target"] in {
        "taxonomy",
        "noise",
        "miscat",
        "fitness",
    }

    # Shadow guarantee: no new run on the live artifact (PB-1/EX-5).
    db = BathoBundle(repo)
    runs_after = len(db._reader.get_all_runs() or [])
    db.close()
    assert runs_after == runs_before

    attempts = [e["payload"] for e in read_journal(repo) if e["op"] == ATTEMPT_OP]
    assert attempts[-1]["decision"]["status"] == "accepted"
    assert attempts[-1]["runs"]["published_run_uuid"] == ""


def test_quarantine_flood_rejected_and_flipped_to_discarded(repo: Path) -> None:
    """EC-3 quarantine-flood probe, end to end: hiding every unresolved
    stub regresses the protected `hidden` axis ⇒ reject + RB-1 flip."""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    plugin_path = _write_plugin(repo, "gen_flood.yaml", FLOOD_PLUGIN)

    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "rejected", result.message
    assert result.reason == "protected_regression:hidden"

    text = plugin_path.read_text(encoding="utf-8")
    assert "state: discarded" in text
    assert "state_reason:" in text

    # The post-flip hashes are recorded — the next trial sees no pending
    # candidate (the discarded file is not re-detected forever).
    followup = run_refine_trial(RefineLoopOptions(root=repo))
    assert followup.outcome == "no_proposal"


def test_apply_mode_refused_without_unattended_enabled(repo: Path) -> None:
    result = run_refine_trial(RefineLoopOptions(root=repo, mode="apply"))
    assert not result.success
    assert "unattended_enabled" in result.message


def test_plugin_apply_journals_plugin_apply_op(repo: Path) -> None:
    """PL-3: the applier appends one `plugin_apply` entry after the durable
    commit; dry-run appends nothing."""
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    before = [e for e in read_journal(repo) if e["op"] == PLUGIN_APPLY_OP]
    _write_plugin(repo, "gen_tax.yaml", TAXONOMY_PLUGIN)
    result = run_plugins_apply(PluginsApplyOptions(root=repo, dry_run=False))
    assert result.success
    after = [e for e in read_journal(repo) if e["op"] == PLUGIN_APPLY_OP]
    assert len(after) == len(before) + 1
    payload = after[-1]["payload"]
    assert payload["run_uuid"] == result.run_uuid
    assert any(
        rec["file"].endswith("gen_tax.yaml") and rec["sha256"]
        for rec in payload["plugins"]
    )

    dry_before = len(after)
    dry = run_plugins_apply(PluginsApplyOptions(root=repo, dry_run=True))
    assert dry.success
    assert (
        len([e for e in read_journal(repo) if e["op"] == PLUGIN_APPLY_OP]) == dry_before
    )


# --- skill-driven loop state (journal-derived budget + stall) --------------


def _seed_attempt(
    root: Path,
    *,
    status: str,
    elapsed_min: float,
    files: list[dict] | None = None,
) -> None:
    from batho.modules.agent_layer import ATTEMPT_OP
    from batho.modules.agent_layer.journal import append_journal_entries

    append_journal_entries(
        root,
        [
            {
                "op": ATTEMPT_OP,
                "payload": {
                    "attempt_id": f"att_seed_{status}_{elapsed_min}",
                    "iteration": 0,
                    "declared_target": "",
                    "proposal": {"files": files or []},
                    "eval": {"val_bpb": 10.0},
                    "decision": {"status": status, "reason": "seed"},
                    "cost": {"elapsed_min": elapsed_min, "llm_calls": 0},
                },
                "source_file": "test",
                "run_uuid": "",
                "member_digest": None,
                "member_ids": [],
            }
        ],
    )


def test_budget_exhausted_is_a_typed_stop_from_the_journal(repo: Path) -> None:
    """EX-3, skill-driven: no persistent process — the budget is the
    cumulative trial time in the ledger; the gate fires pre-invocation."""
    _seed_attempt(repo, status="accepted", elapsed_min=40.0)
    _seed_attempt(repo, status="rejected", elapsed_min=4.0)
    result = run_refine_trial(RefineLoopOptions(root=repo, budget_minutes=45.0))
    assert result.success
    assert result.outcome == "budget_exhausted"
    assert result.details["used_min"] == pytest.approx(44.0)
    # raising the budget is the explicit human reset
    continued = run_refine_trial(RefineLoopOptions(root=repo, budget_minutes=100.0))
    assert continued.outcome != "budget_exhausted"


def test_stall_fires_after_k_rejects_and_self_heals_on_new_candidate(
    repo: Path,
) -> None:
    """WF-4, skill-driven: K consecutive rejects with nothing pending ⇒
    typed `stalled`; writing a NEW candidate always gets its trial."""
    for _ in range(3):
        _seed_attempt(repo, status="rejected", elapsed_min=0.1)
    stalled = run_refine_trial(RefineLoopOptions(root=repo))
    assert stalled.success
    assert stalled.outcome == "stalled"
    assert stalled.details["streak"] == 3

    # a fresh candidate is never blocked by the streak — the predicate
    # judges it (taxonomy tag ⇒ accepted on this fixture)
    _write_plugin(repo, "gen_tax.yaml", TAXONOMY_PLUGIN)
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.outcome == "accepted", result.message


# --- task-20 RB-1: published-file guard (apply_published baseline) ---------


def _seed_apply_published(
    root: Path,
    *,
    plugin_hashes: dict[str, str],
    published_files: list[str] | None = None,
) -> None:
    """One ``apply_published`` entry, exactly the shape refine_apply
    records (task-20 F1). The live journaling call lives in the MCP tool
    (coordinating agent's file); detection works from the journal alone,
    so tests seed the journal directly."""
    from batho.modules.agent_layer.journal import append_journal_entries

    append_journal_entries(
        root,
        [
            {
                "op": APPLY_PUBLISHED_OP,
                "payload": {
                    "plugin_hashes": dict(sorted(plugin_hashes.items())),
                    "published_files": published_files or sorted(plugin_hashes),
                    "stripped_files": [],
                    "source": "mcp",
                },
                "source_file": "test",
                "run_uuid": "",
                "member_digest": None,
                "member_ids": [],
            }
        ],
    )


def test_published_file_not_candidate(repo: Path) -> None:
    """task-20 RB-1: a plugin published via refine_apply between the
    baseline anchor and a trial is already-published — a plugin dir
    identical to the published state yields NO candidates ⇒ no_proposal
    (nothing pending), not a bundled re-evaluation of published files."""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    path = _write_plugin(repo, "a.yaml", TAXONOMY_PLUGIN)
    _seed_apply_published(repo, plugin_hashes={"a.yaml": _hash_text(path)})

    assert detect_pending_candidates(repo) == {}
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "no_proposal", result.message


def test_new_file_alone_is_candidate(repo: Path) -> None:
    """task-20 RB-1: after a publication, ONLY new files are candidates —
    the published file is excluded from the trial candidate set (and so
    from any RB-1 flip)."""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    a_path = _write_plugin(repo, "a.yaml", TAXONOMY_PLUGIN)
    _seed_apply_published(repo, plugin_hashes={"a.yaml": _hash_text(a_path)})
    b_path = _write_plugin(repo, "b.yaml", TAXONOMY_PLUGIN_B)

    assert detect_pending_candidates(repo) == {"b.yaml": _hash_text(b_path)}
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "accepted", result.message  # the new file gets its trial


def test_rejection_flips_only_candidate(repo: Path) -> None:
    """task-20 RB-1, the local-cymbal replay at unit level (F5-1): a.yaml
    published via refine_apply AFTER the anchor, then a rejecting b.yaml —
    the trial rejects and flips ONLY b.yaml to discarded; the published
    a.yaml is byte-identical afterwards. (Pre-fix the baseline was the
    last attempt's hashes, so a.yaml differed from it and was flipped
    too — the production hazard this guard makes impossible.)"""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    a_path = _write_plugin(repo, "a.yaml", TAXONOMY_PLUGIN)
    _seed_apply_published(repo, plugin_hashes={"a.yaml": _hash_text(a_path)})
    b_path = _write_plugin(repo, "b.yaml", FLOOD_PLUGIN)
    assert detect_pending_candidates(repo) == {"b.yaml": _hash_text(b_path)}

    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "rejected", result.message
    assert result.reason == "protected_regression:hidden"
    b_text = b_path.read_text(encoding="utf-8")
    assert "state: discarded" in b_text
    assert "state_reason:" in b_text
    # the published file was NOT touched — no state lines inserted
    assert a_path.read_text(encoding="utf-8") == TAXONOMY_PLUGIN

    # convergence: the post-flip hashes are the next baseline — nothing pending
    followup = run_refine_trial(RefineLoopOptions(root=repo))
    assert followup.outcome == "no_proposal"


def test_latest_baseline_wins(repo: Path) -> None:
    """task-20 RB-1: two apply_published entries — the entry at the
    greatest journal position is the baseline (append-only, ties
    impossible). a.yaml at the LATEST published hash is not a candidate;
    reverted to the superseded hash it is one again."""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    body_v1 = TAXONOMY_PLUGIN
    body_v2 = TAXONOMY_PLUGIN.replace("version: 1.0.0", "version: 1.0.1")
    path = _write_plugin(repo, "a.yaml", body_v1)
    h1 = _hash_text(path)
    _seed_apply_published(repo, plugin_hashes={"a.yaml": h1})
    path.write_text(body_v2, encoding="utf-8")
    h2 = _hash_text(path)
    _seed_apply_published(repo, plugin_hashes={"a.yaml": h2})
    assert h1 != h2

    # latest publication (h2) is the baseline — the file at h2 is not pending
    assert detect_pending_candidates(repo) == {}
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "no_proposal", result.message

    # reverted to the superseded h1 ⇒ differs from the latest baseline ⇒ candidate
    path.write_text(body_v1, encoding="utf-8")
    assert detect_pending_candidates(repo) == {"a.yaml": h1}


def test_backward_compat_no_apply_entries(repo: Path) -> None:
    """task-20 RB-1: a journal with only ``attempt`` entries detects
    candidates exactly as before — files differing from the last attempt's
    recorded ruleset hashes; a file matching it is never a candidate."""
    assert run_refine_trial(RefineLoopOptions(root=repo)).outcome == "no_proposal"
    a_path = _write_plugin(repo, "a.yaml", TAXONOMY_PLUGIN)
    accepted = run_refine_trial(RefineLoopOptions(root=repo))
    assert accepted.outcome == "accepted", accepted.message
    b_path = _write_plugin(repo, "b.yaml", TAXONOMY_PLUGIN_B)

    # the accepted attempt recorded {a.yaml: H} — only b.yaml is pending
    assert detect_pending_candidates(repo) == {"b.yaml": _hash_text(b_path)}
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert result.outcome == "accepted", result.message

    # legacy seeded entries (proposal.files only, no inputs) detect the same
    _seed_attempt(
        repo,
        status="accepted",
        elapsed_min=0.1,
        files=[
            {"file": "a.yaml", "sha256": _hash_text(a_path)},
            {"file": "b.yaml", "sha256": _hash_text(b_path)},
        ],
    )
    assert detect_pending_candidates(repo) == {}


def test_trial_leaves_no_scratch_residue(repo: Path) -> None:
    """Every trial used to leave an empty .batho-scratch/ at the repo root
    (the attempt dir was cleaned; its parent was not)."""
    _write_plugin(repo, "a.yaml", TAXONOMY_PLUGIN)
    result = run_refine_trial(RefineLoopOptions(root=repo))
    assert result.success
    assert not (repo / ".batho-scratch").exists(), "scratch parent must not linger"
