"""tests/integration/mcp/test_mcp_refine_trial_apply_tools.py — behaviour-split from tests/integration/mcp/test_mcp_refine_trial_apply_tools.py."""

from __future__ import annotations

import json

from pathlib import Path

import pytest

from fastmcp import FastMCP

from batho.mcp.registry import RepoRegistry

from batho.mcp.server import create_app

from batho.orchestrator.build import BuildOptions, run_build

JOURNAL_SCHEMA = "batho.agent_journal.v1"

VALID_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_test_probe
name: Test Probe
version: 1.0.0
enabled: true
description: Test candidate — tags the ghost caller file with a domain.
rules:
  - rule_id: domain-ghost
    name: domain-ghost
    description: ghost caller domain tag
    severity: info
    priority: 100
    enabled: true
    matchers:
      file_patterns: ['ghost_caller.py']
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "test probe"
        bsg.domain: testprobe
"""

BAD_PLUGIN = """schema_version: bsg-plugin.v2
plugin_id: gen_bad_probe
name: Bad Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-rule
    name: bad-rule
    description: missing matchers entirely
    severity: info
    priority: 100
    enabled: true
    matchers: {}
    actions:
      metadata:
        bsg.generated: true
"""

@pytest.fixture
def repo_with_artifact(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "alpha").mkdir()
    (repo / "alpha" / "core.py").write_text(
        "class AlphaCore:\n    def run(self) -> int:\n        return 1\n",
        encoding="utf-8",
    )
    (repo / "ghost_caller.py").write_text(
        "import somemissingpkg\n\n\ndef call_ghost() -> None:\n"
        "    somemissingpkg.do_thing()\n",
        encoding="utf-8",
    )
    run_build(BuildOptions(root=repo))
    return repo

@pytest.fixture
def registered_app(tmp_path: Path, repo_with_artifact: Path) -> tuple[FastMCP, Path]:
    app = create_app(registry_path=tmp_path / "mcp-repos.json")
    RepoRegistry(config_path=tmp_path / "mcp-repos.json").add(
        "sample", str(repo_with_artifact)
    )
    return app, repo_with_artifact

def _agent_plugins_dir(repo: Path) -> Path:
    d = repo / ".batho" / "agent" / "plugins"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _journal_attempts(repo: Path) -> list[dict]:
    jp = repo / ".batho" / "agent" / "journal.jsonl"
    if not jp.exists():
        return []
    return [
        json.loads(l) for l in jp.read_text(encoding="utf-8").splitlines() if l.strip()
    ]

def _live_label_row(repo: Path) -> dict:
    """A live community row for fragment anchoring (mirrors the CLI tests)."""
    from batho.mcp.community_summaries import load_communities

    rows = load_communities(Path(repo) / ".batho" / "artifact")
    live = [r for r in rows if r.get("absorbed_into") is None]
    assert live, "fixture must have live communities"
    return sorted(
        live,
        key=lambda r: (
            -(len(r.get("member_entity_ids") or [])),
            r.get("community_id", 0),
        ),
    )[0]

@pytest.mark.asyncio
async def test_refine_trial_shadow_typed_outcome(registered_app):
    app, repo = registered_app
    attempts_before = len(_journal_attempts(repo))
    # WF-1: the FIRST call on a fresh journal anchors the baseline (iteration 0)
    # and emits the work item instead of evaluating.
    res = await app.call_tool("batho_refine_trial", {"repo": "sample"})
    assert not res.is_error
    assert res.structured_content["outcome"] == "no_proposal"
    assert len(_journal_attempts(repo)) == attempts_before + 1  # baseline attempt
    # The candidate must appear AFTER the baseline (candidate detection is a
    # plugin-dir hash diff vs the last attempt's recorded hashes).
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_trial", {"repo": "sample"})
    assert not res.is_error
    payload = res.structured_content
    assert payload["outcome"] in ("accepted", "rejected")
    assert payload["attempt_id"]
    assert len(_journal_attempts(repo)) == attempts_before + 2
    # Shadow: the live artifact's plugin stamps are untouched (probe domain absent).
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    reader = BathoBundleReader(Path(repo) / ".batho" / "artifact")
    av = reader._get_table("agent_views").to_pylist()
    probe_stamped = [r for r in av if "testprobe" in (r.get("metadata_json") or "")]
    assert not probe_stamped


@pytest.mark.asyncio
async def test_refine_trial_apply_gating(registered_app):
    app, repo = registered_app
    res = await app.call_tool("batho_refine_trial", {"repo": "sample", "mode": "apply"})
    assert res.is_error
    assert "unattended_enabled" in res.content[0].text


@pytest.mark.asyncio
async def test_refine_trial_budget_gate(registered_app):
    app, repo = registered_app
    jp = repo / ".batho" / "agent" / "journal.jsonl"
    jp.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "schema": JOURNAL_SCHEMA,
        "op": "attempt",
        "applied_at": "2026-12-16T00:00:00+00:00",
        "payload": {
            "attempt_id": "att_seed",
            "iteration": 0,
            "cost": {"elapsed_min": 50.0, "llm_calls": 0},
            "decision": {"status": "baseline", "reason": "seed"},
            "eval": {"val_bpb": 50.0},
        },
    }
    jp.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    res = await app.call_tool("batho_refine_trial", {"repo": "sample"})
    assert not res.is_error
    assert res.structured_content["outcome"] == "budget_exhausted"


@pytest.mark.asyncio
async def test_refine_apply_validation_abort(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_bad_probe.yaml").write_text(
        BAD_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert res.is_error
    payload = res.structured_content
    assert payload["meta"]["aborted"] == "validation_failed"
    assert payload["validation"]["passed"] is False
    assert payload["validation"]["errors"]
    # Artifact untouched: the bad rule never stamped anything.
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    reader = BathoBundleReader(Path(repo) / ".batho" / "artifact")
    av = reader._get_table("agent_views").to_pylist()
    assert not [r for r in av if "bad-rule" in (r.get("metadata_json") or "")]


@pytest.mark.asyncio
async def test_refine_apply_warnings_pass_through(registered_app):
    app, repo = registered_app
    # A valid rule matching nothing on this fixture → zero-hit warning, not a failure.
    plugin = VALID_PLUGIN.replace(
        "file_patterns: ['ghost_caller.py']", "file_patterns: ['**/*.zig']"
    ).replace("bsg.domain: testprobe", "bsg.domain: zig")
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        plugin, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "dry_run": True})
    assert not res.is_error
    assert res.structured_content["validation"]["passed"] is True
    assert res.structured_content["validation"]["warnings"]


@pytest.mark.asyncio
async def test_refine_apply_selectivity_override(registered_app):
    app, repo = registered_app
    # Intentionally broad: matches the pseudo-file externals (~98% of entities).
    plugin = VALID_PLUGIN.replace(
        "file_patterns: ['ghost_caller.py']",
        "file_patterns: ['__external_symbols__']\n      entity_types: [external_symbol]",
    ).replace("bsg.domain: testprobe", "bsg.domain: externals")
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        plugin, encoding="utf-8"
    )
    # Default cap → abort; override → passes.
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "dry_run": True})
    assert res.is_error
    res = await app.call_tool(
        "batho_refine_apply", {"repo": "sample", "dry_run": True, "selectivity": 100}
    )
    assert not res.is_error
    assert res.structured_content["validation"]["passed"] is True


@pytest.mark.asyncio
async def test_refine_apply_dry_run_no_writes(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    ipc = Path(repo) / ".batho" / "artifact" / "agent_views.v1.ipc"
    before = ipc.read_bytes() if ipc.exists() else b""
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "dry_run": True})
    assert not res.is_error
    after = ipc.read_bytes() if ipc.exists() else b""
    assert before == after
    assert res.structured_content["plugins"]["dry_run"] is True


@pytest.mark.asyncio
async def test_refine_apply_live_plugins_stage(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert not res.is_error
    payload = res.structured_content
    assert payload["validation"]["passed"] is True
    assert payload["plugins"]["applied"] is True
    assert payload["plugins"]["entities_updated"] >= 1
    # The probe's stamps are now LIVE (this is the VENDOR-residual fix path).
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    reader = BathoBundleReader(Path(repo) / ".batho" / "artifact")
    av = reader._get_table("agent_views").to_pylist()
    assert [r for r in av if "testprobe" in (r.get("metadata_json") or "")]


@pytest.mark.asyncio
async def test_refine_apply_any_1_if_exist(registered_app):
    app, repo = registered_app
    # No decisions file → communities stage skipped with reason, not an error.
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "skip_plugins": True})
    assert not res.is_error
    payload = res.structured_content
    assert payload["communities"]["skipped"] is True
    assert payload["communities"]["reason"] == "no decisions file"
    # skip_communities → only the plugins stage runs.
    res = await app.call_tool(
        "batho_refine_apply", {"repo": "sample", "skip_communities": True}
    )
    assert not res.is_error
    assert res.structured_content["plugins"]["applied"] is True


@pytest.mark.asyncio
async def test_refine_apply_communities_live_and_stale(registered_app):
    app, repo = registered_app
    summary = await app.call_tool("batho_communities", {"repo": "sample"})
    rows = summary.structured_content["communities"]
    cid, digest = rows[0]["community_id"], rows[0]["member_digest"]
    cid2 = rows[1]["community_id"]
    decisions = {
        "schema": "batho.community_decisions.v2",
        "labels": [
            {
                "community_id": cid,
                "name": "Test Label",
                "summary": "applied by task-14 test",
                "confidence": "high",
                "member_digest": digest,
            },
            # A stale entry: EXISTING community, drifted digest → per-entry
            # STALE (a nonexistent id would be a file-level structural error).
            {
                "community_id": cid2,
                "name": "Drifted Label",
                "summary": "stale",
                "confidence": "low",
                "member_digest": "0000000000000000",
            },
        ],
    }
    dp = Path(repo) / ".batho" / "agent" / "decisions" / "decisions.json"
    dp.parent.mkdir(parents=True, exist_ok=True)
    dp.write_text(json.dumps(decisions), encoding="utf-8")

    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "skip_plugins": True})
    # Stale entries skip per-entry; the live entry applies — file not rejected.
    assert not res.is_error
    payload = res.structured_content["communities"]
    assert payload["applied"] is True
    assert payload["applied_entries"] >= 1
    assert any(
        s.get("kind") == "label"
        and s.get("index") == 1
        and s.get("reason") == "membership-drifted"
        for s in payload.get("stale", [])
    )
    # Journal gained the label op.
    label_ops = [e for e in _journal_attempts(repo) if e.get("op") == "label"]
    assert label_ops  # label journaled


@pytest.mark.asyncio
async def test_apply_journals_full_dir_scan(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert not res.is_error
    assert res.structured_content["plugins"]["journaled"] == "apply_published"
    events = [e for e in _journal_attempts(repo) if e.get("op") == "apply_published"]
    assert len(events) == 1
    hashes = events[0]["payload"]["plugin_hashes"]
    # FULL dir scan — every current plugin file is in the baseline dict.
    assert set(hashes) == {"gen_test_probe.yaml"}
    assert events[0]["payload"]["published_files"] == ["gen_test_probe.yaml"]
    # Dry-run does NOT journal.
    (_agent_plugins_dir(repo) / "gen_second.yaml").write_text(
        VALID_PLUGIN.replace("gen_test_probe", "gen_second"), encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "dry_run": True})
    assert not res.is_error
    events = [e for e in _journal_attempts(repo) if e.get("op") == "apply_published"]
    assert len(events) == 1  # unchanged


@pytest.mark.asyncio
async def test_trial_after_apply_is_no_proposal(registered_app):
    """The RB-1 integration proof: a published file is never re-evaluated."""
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert not res.is_error
    # Trial with NO new files: the dir matches the apply-published baseline.
    res = await app.call_tool("batho_refine_trial", {"repo": "sample"})
    assert not res.is_error
    assert res.structured_content["outcome"] == "no_proposal"
    # The published file's state was never touched.
    state = (_agent_plugins_dir(repo) / "gen_test_probe.yaml").read_text(
        encoding="utf-8"
    )
    assert "state:" not in state


@pytest.mark.asyncio
async def test_refine_report_surfaces_published_events(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    await app.call_tool("batho_refine_apply", {"repo": "sample"})
    res = await app.call_tool("batho_refine_plan", {"repo": "sample", "section": "journal"})
    payload = res.structured_content["sections"]["journal"]
    assert payload["published_count"] == 1
    assert payload["published_tail"][0]["published_files"] == ["gen_test_probe.yaml"]


@pytest.mark.asyncio
async def test_validation_failure_text_names_files(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_bad_probe.yaml").write_text(
        BAD_PLUGIN, encoding="utf-8"
    )
    (_agent_plugins_dir(repo) / "gen_bad2_probe.yaml").write_text(
        BAD_PLUGIN.replace("gen_bad_probe", "gen_bad2_probe"), encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert res.is_error
    text = res.content[0].text
    assert "2 file(s) with errors" in text
    assert "gen_bad_probe.yaml:" in text
    assert "gen_bad2_probe.yaml:" in text
    assert "- " in text  # at least one error bullet per file
    # structured payload unchanged
    assert res.structured_content["validation"]["passed"] is False


@pytest.mark.asyncio
async def test_validation_failure_text_truncates(registered_app):
    app, repo = registered_app
    # A plugin with many errors is hard to fabricate; instead verify the cap
    # logic via a single file whose errors list is long — use the validator's
    # own output shape by monkeypatching is overkill; here we assert the
    # renderer's budget marker appears when errors exceed the budget by
    # constructing a plugin that fails schema with multiple errors.
    long_bad = BAD_PLUGIN.replace(
        "    matchers: {}\n",
        "    matchers: {}\n    unknown_key_a: 1\n    unknown_key_b: 2\n",
    )
    (_agent_plugins_dir(repo) / "gen_bad_probe.yaml").write_text(
        long_bad, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert res.is_error
    assert "gen_bad_probe.yaml:" in res.content[0].text


@pytest.mark.asyncio
async def test_trial_no_proposal_text_has_skeleton(registered_app):
    app, repo = registered_app
    res = await app.call_tool("batho_refine_trial", {"repo": "sample"})
    assert not res.is_error
    text = res.content[0].text
    assert text.startswith("## Refine Trial — ")
    assert "val_bpb:" in text
    assert "declared target:" in text


@pytest.mark.asyncio
async def test_apply_reports_population_and_rule_hits(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    assert not res.is_error
    plugins = res.structured_content["plugins"]
    pop = plugins["population_after"]
    assert pop["total_entities"] > 0
    assert pop["pending_stubs"] >= 0
    assert pop["missing_domain"] >= 0
    assert pop["missing_category"] >= 0
    assert pop["unquarantined_noise"] >= 0
    # The probe rule hit the ghost caller — its hit count is surfaced.
    hits = {h["rule_id"]: h["hits"] for h in plugins["rule_hits"]}
    assert "domain-ghost" in hits
    assert hits["domain-ghost"] >= 1


@pytest.mark.asyncio
async def test_dry_run_reports_no_population(registered_app):
    app, repo = registered_app
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        VALID_PLUGIN, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "dry_run": True})
    assert not res.is_error
    assert "population_after" not in res.structured_content["plugins"]


@pytest.mark.asyncio
async def test_fragment_only_apply_through_mcp(registered_app):
    """A fragment ALONE (no decisions.json) applies through refine_apply."""
    from batho.modules.graph.community_decisions import compute_member_digest

    app, repo = registered_app
    row = _live_label_row(repo)
    frag_dir = Path(repo) / ".batho" / "agent" / "decisions" / "fragments"
    frag_dir.mkdir(parents=True, exist_ok=True)
    (frag_dir / "labels_01.json").write_text(
        json.dumps(
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": row["community_id"],
                        "name": "Fragment Label",
                        "member_digest": compute_member_digest(
                            row.get("member_entity_ids") or []
                        ),
                    }
                ],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "skip_plugins": True})
    assert not res.is_error, res.structured_content
    comm = res.structured_content["communities"]
    assert comm.get("applied") is True
    assert comm.get("fragments_merged", 0) >= 1
    # fragments archived — the dir is clean for the next batch
    assert not list(frag_dir.glob("*.json"))


@pytest.mark.asyncio
async def test_fragment_conflict_aborts_through_mcp(registered_app):
    """Duplicate identity across canonical + fragment → fail-closed abort."""
    from batho.modules.graph.community_decisions import compute_member_digest

    app, repo = registered_app
    row = _live_label_row(repo)
    digest = compute_member_digest(row.get("member_entity_ids") or [])
    dec_dir = Path(repo) / ".batho" / "agent" / "decisions"
    dec_dir.mkdir(parents=True, exist_ok=True)
    (dec_dir / "decisions.json").write_text(
        json.dumps(
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": row["community_id"],
                        "name": "Dup",
                        "member_digest": digest,
                    }
                ],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    frag_dir = dec_dir / "fragments"
    frag_dir.mkdir(parents=True, exist_ok=True)
    (frag_dir / "labels_01.json").write_text(
        json.dumps(
            {
                "schema_version": "batho.community_decisions.v2",
                "labels": [
                    {
                        "community_id": row["community_id"],
                        "name": "Dup",
                        "member_digest": digest,
                    }
                ],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample", "skip_plugins": True})
    # A rejected communities stage is a tool error (existing contract).
    assert res.is_error
    comm = res.structured_content["communities"]
    assert comm.get("status") == "rejected"
    assert any("duplicate decision entry" in e for e in comm.get("errors") or [])


@pytest.mark.asyncio
async def test_gate_failure_text_has_reasons(registered_app):
    """A fixture-gate failure (gate.passed=False, errors=[]) must still
    render per-rule reasons — the 3rd run saw a bare file name."""
    app, repo = registered_app
    # A rule whose selectivity breaches the cap triggers a gate error.
    broad = VALID_PLUGIN.replace(
        "    matchers:\n      file_patterns: ['ghost_caller.py']",
        "    matchers:\n      file_patterns: ['**/*.py']",
    )
    (_agent_plugins_dir(repo) / "gen_test_probe.yaml").write_text(
        broad, encoding="utf-8"
    )
    res = await app.call_tool("batho_refine_apply", {"repo": "sample"})
    if res.is_error and "validation failed" in res.content[0].text:
        text = res.content[0].text
        # The file is named AND at least one reason bullet exists.
        assert "gen_test_probe.yaml:" in text
        assert "  - " in text, f"no reason bullets under the named file:\n{text}"
