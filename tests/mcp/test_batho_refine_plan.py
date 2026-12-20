"""Contract tests for task-68 / MT-10: merged read-only batho_refine_plan tool."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import refine_plan as refine_plan_module
from batho.mcp.server import create_app
from batho.modules.agent_layer import ATTEMPT_OP, APPLY_PUBLISHED_OP
from batho.modules.agent_layer.journal import append_journal_entries
from batho.modules.agent_layer.residuals import (
    RESIDUALS_SCHEMA,
    read_residuals,
    residuals_path,
)
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.orchestrator.build import BuildOptions, run_build
from batho.orchestrator.refine_loop import candidate_state
from batho.mcp.status import read_table_or_none as _read_table, table_rows as _table_rows
from batho.mcp._support import reader_for_root as _get_reader

_FIXTURE_REPO = Path(__file__).resolve().parents[1] / "fixtures" / "enrich_repo"

PLUGIN_BODY = """plugin_id: gen_plan_test
version: 1.0.0
title: Test candidate
rules:
  - id: tag-plan-test
    title: Tag plan test
    kind: entity_tag
    selector:
      entity_types: [FUNCTION]
    tag: plan-test
"""


@pytest.fixture(scope="module")
def sample_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("refine_plan_fixture") / "enrich_repo"
    shutil.copytree(
        _FIXTURE_REPO,
        root,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    result = run_build(BuildOptions(root=root))
    assert result.success, f"Build failed: {result.warnings}"
    return root


@pytest.fixture()
def isolated_repo(sample_repo: Path, tmp_path: Path) -> Path:
    dest = tmp_path / "repo"
    shutil.copytree(sample_repo, dest)
    return dest


def _make_app(
    root: Path,
    *,
    profile: str = "harness",
    registry_path: Path | None = None,
) -> FastMCP:
    return create_app(
        root=str(root),
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False},
        registry_path=registry_path or root.parent / "mcp-repos.json",
    )


def _app_for_repo(repo: Path, *, profile: str = "harness") -> FastMCP:
    from batho.mcp.registry import RepoRegistry

    registry_path = repo.parent / "mcp-repos.json"
    registry = RepoRegistry(config_path=registry_path)
    registry.add("sample", str(repo))
    return create_app(
        registry_path=registry_path,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


def _snapshot(root: Path) -> dict[str, tuple[bytes | None, int, int]]:
    out: dict[str, tuple[bytes | None, int, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        stat = path.stat()
        if path.is_file():
            out[rel] = (path.read_bytes(), stat.st_size, stat.st_mtime_ns)
        elif path.is_dir():
            out[rel] = (None, stat.st_mode, stat.st_mtime_ns)
    return out


def _real_entity_ids(root: Path) -> set[str]:
    reader = _get_reader(str(root))
    table, error = _read_table(reader, "agent_views")
    assert table is not None and error is None
    return {
        str(row.get("entity_id"))
        for row in _table_rows(table)
        if isinstance(row, dict) and row.get("entity_id")
    }


async def _call(
    app: FastMCP,
    args: dict[str, Any] | None = None,
) -> Any:
    return await app.call_tool("batho_refine_plan", args or {})


def _payload(res: Any) -> dict[str, Any]:
    assert not res.is_error, res.content[0].text if res.content else res
    return res.structured_content


def test_module_contract_constants() -> None:
    assert refine_plan_module.TOOL_NAMES == ("batho_refine_plan",)
    assert callable(refine_plan_module.register)


@pytest.mark.asyncio
async def test_default_control_fields_candidate_detection_and_schema(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    tools = {tool.name: tool for tool in await app.list_tools()}
    assert "batho_refine_plan" in tools
    tool = tools["batho_refine_plan"]
    assert tool.title == "Batho Refine Plan"
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema.get("x-batho-schema-version") == 1

    res = await _call(app, {})
    payload = _payload(res)
    required = {
        "artifact_generation",
        "journal_head",
        "plugin_hash",
        "bundle_hash",
        "candidate_detection",
        "journal_available",
        "budget",
        "stall",
        "journal",
        "residual",
        "residual_status",
    }
    assert required <= set(payload)
    assert isinstance(payload["artifact_generation"], int)
    assert payload["candidate_detection"] == candidate_state(sample_repo)
    assert payload["journal_available"] == payload["candidate_detection"]["journal_available"]
    assert isinstance(payload["plugin_hash"], str) and payload["plugin_hash"]
    assert set(payload["budget"]) == {
        "spent_min",
        "budget_min",
        "usable_min",
        "remaining_min",
    }
    assert set(payload["stall"]) == {"stall_streak", "stall_threshold"}
    assert set(payload["sections"]) == {"summary"}
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["resolved_via"] in ("explicit", "sole_artifact")

    validator = Draft202012Validator(tool.output_schema)
    errors = sorted(validator.iter_errors(payload), key=lambda exc: list(exc.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


@pytest.mark.asyncio
async def test_section_parsing_matrix(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    default = _payload(await _call(app, {}))
    assert set(default["sections"]) == {"summary"}

    plus = _payload(await _call(app, {"section": "gaps+fitness"}))
    assert set(plus["sections"]) == {"gaps", "fitness"}

    comma = _payload(await _call(app, {"section": "gaps,fitness"}))
    assert set(comma["sections"]) == {"gaps", "fitness"}

    duped = _payload(await _call(app, {"section": "gaps+gaps,gaps"}))
    assert set(duped["sections"]) == {"gaps"}

    sections_arg = _payload(
        await _call(app, {"section": "gaps", "sections": ["fitness", "journal"]})
    )
    assert set(sections_arg["sections"]) == {"gaps", "fitness", "journal"}

    sections_only = _payload(await _call(app, {"sections": ["gaps"]}))
    assert set(sections_only["sections"]) == {"gaps"}

    sections_default = _payload(
        await _call(app, {"section": "summary", "sections": ["gaps"]})
    )
    assert set(sections_default["sections"]) == {"summary", "gaps"}

    all_payload = _payload(await _call(app, {"section": "all"}))
    assert set(all_payload["sections"]) == {
        "summary",
        "gaps",
        "fitness",
        "journal",
        "candidates",
        "communities",
    }

    combo_all = _payload(await _call(app, {"section": "gaps+all"}))
    assert set(combo_all["sections"]) == set(all_payload["sections"])

    bad = await _call(app, {"section": "bogus"})
    assert bad.is_error
    assert bad.structured_content["error_type"] == "client_error"
    assert "Allowed sections" in bad.content[0].text

    bad_sections = await _call(app, {"section": "summary", "sections": ["nope"]})
    assert bad_sections.is_error
    assert "Allowed sections" in bad_sections.content[0].text


@pytest.mark.asyncio
async def test_gaps_parity_with_refine_report(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo, profile="all")
    plan_res = await app.call_tool("batho_refine_plan", {"repo": "sample", "section": "gaps"})
    report_res = await app.call_tool("refine_report", {"repo": "sample", "section": "gaps"})
    assert not plan_res.is_error
    assert not report_res.is_error
    plan_gaps = plan_res.structured_content["sections"]["gaps"]
    report_gaps = report_res.structured_content["sections"]["gaps"]
    assert "samples_by_gap" in plan_gaps
    plan_without_samples = {
        key: value for key, value in plan_gaps.items() if key != "samples_by_gap"
    }
    assert plan_without_samples == report_gaps

    real_ids = _real_entity_ids(sample_repo)
    samples = plan_gaps["samples_by_gap"]
    assert set(samples) <= {gap["gap"] for gap in plan_gaps["gaps"]}
    for ids in samples.values():
        assert ids == sorted(set(ids))
        assert len(ids) <= 10
        assert set(ids) <= real_ids


@pytest.mark.asyncio
async def test_samples_cap_and_include_samples_toggle(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    real_ids = _real_entity_ids(sample_repo)
    capped = _payload(
        await _call(
            app,
            {"section": "gaps", "include_samples": True, "sample_limit": 2},
        )
    )
    samples = capped["sections"]["gaps"]["samples_by_gap"]
    assert samples
    for ids in samples.values():
        assert len(ids) <= 2
        assert ids == sorted(set(ids))
        assert set(ids) <= real_ids

    disabled = _payload(
        await _call(app, {"section": "gaps", "include_samples": False})
    )
    assert disabled["sections"]["gaps"]["samples_by_gap"] == {}
    zero = _payload(await _call(app, {"section": "gaps", "sample_limit": 0}))
    assert zero["sections"]["gaps"]["samples_by_gap"] == {}


@pytest.mark.asyncio
async def test_scope_filters_samples_and_populations(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    unscoped = _payload(await _call(app, {"section": "gaps+fitness"}))
    scoped = _payload(
        await _call(
            app,
            {"section": "gaps+fitness", "scope": {"dir": "dist"}},
        )
    )
    assert scoped["scope_applied"] == "samples_and_populations"
    assert scoped["meta"]["scope"] == {"dir": "dist"}
    scoped_gaps = scoped["sections"]["gaps"]
    noise_scoped = [
        gap for gap in scoped_gaps["gaps"] if gap["gap"] == "noise_path_entities_not_quarantined"
    ]
    assert noise_scoped
    noise_ids = set(scoped_gaps["samples_by_gap"].get("noise_path_entities_not_quarantined", []))
    assert noise_ids
    reader = _get_reader(str(sample_repo))
    file_paths = {
        int(row["file_id"]): str(row["file_path"]).replace("\\", "/")
        for row in (reader.get_all_file_tracking() or {}).values()
        if isinstance(row, dict) and "file_id" in row
    }
    table, _ = _read_table(reader, "agent_views")
    ids_by_file = {
        str(row["entity_id"]): file_paths.get(int(row.get("file_id", -1)), "")
        for row in _table_rows(table)
        if isinstance(row, dict) and row.get("entity_id")
    }
    assert all("/dist/" in ids_by_file[eid] or ids_by_file[eid].startswith("dist/") for eid in noise_ids)
    unscoped_noise = [
        gap
        for gap in unscoped["sections"]["gaps"]["gaps"]
        if gap["gap"] == "noise_path_entities_not_quarantined"
    ]
    assert noise_scoped[0]["count"] <= unscoped_noise[0]["count"]

    bad = await _call(app, {"scope": {"dir": "../outside"}})
    assert bad.is_error
    assert bad.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_candidate_detection_matches_me4_and_candidates_section(isolated_repo: Path) -> None:
    plugin_dir = isolated_repo / ".batho" / "agent" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    plugin_path = plugin_dir / "candidate_plan.yaml"
    plugin_path.write_text(PLUGIN_BODY, encoding="utf-8")

    app = _app_for_repo(isolated_repo)
    payload = _payload(await _call(app, {"section": "candidates"}))
    expected = candidate_state(isolated_repo)
    assert payload["candidate_detection"] == expected
    assert payload["candidate_detection"]["pending_files"] == ["candidate_plan.yaml"]
    assert payload["candidate_detection"]["pending_hashes"] == expected["pending_hashes"]
    candidates_section = payload["sections"]["candidates"]
    assert candidates_section["candidate_detection"] == expected
    assert "gaps" not in candidates_section

    summary = _payload(await _call(app, {}))["sections"]["summary"]
    assert summary["candidate_detection"] == expected
    assert "community_worklist" in summary
    assert "val_bpb" in summary


@pytest.mark.asyncio
async def test_residual_variants(isolated_repo: Path) -> None:
    app = _app_for_repo(isolated_repo)
    path = residuals_path(isolated_repo)

    absent = _payload(await _call(app, {"section": "candidates"}))
    assert absent["residual"] == []
    assert absent["residual_status"] == {
        "present": False,
        "schema": None,
        "warnings": [],
    }

    valid_entry = {
        "kind": "gap",
        "ref": "noise-paths",
        "reason": "infeasible",
        "ownership": "NeedsEngineChange",
        "session": "run-1",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": RESIDUALS_SCHEMA,
                "updated_at": "2026-12-19T00:00:00+00:00",
                "session": "run-1",
                "residuals": [valid_entry],
            }
        ),
        encoding="utf-8",
    )
    valid = _payload(await _call(app, {"section": "candidates"}))
    assert valid["residual"] == [valid_entry]
    assert valid["residual_status"] == {
        "present": True,
        "schema": RESIDUALS_SCHEMA,
        "warnings": [],
    }

    legacy_entries = [{"id": "old", "kind": "infeasible_gap", "summary": "keep"}]
    path.write_text(json.dumps(legacy_entries), encoding="utf-8")
    legacy = _payload(await _call(app, {"section": "candidates"}))
    assert legacy["residual"] == legacy_entries
    assert legacy["residual_status"]["present"] is True
    assert legacy["residual_status"]["schema"] == "legacy"
    assert legacy["residual_status"]["warnings"]

    path.write_text("{broken", encoding="utf-8")
    invalid = _payload(await _call(app, {"section": "candidates"}))
    assert invalid["residual"] == []
    assert invalid["residual_status"]["present"] is True
    assert invalid["residual_status"]["schema"] == "invalid"
    assert invalid["residual_status"]["warnings"]


@pytest.mark.asyncio
async def test_profile_artifact_absent_degradation(
    sample_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = BathoBundleReader.get_run_artifacts

    def without_profile(self: BathoBundleReader, run_uuid: str) -> dict[str, Any]:
        artifacts = dict(original(self, run_uuid) or {})
        artifacts.pop("enrich_profile_json", None)
        artifacts.pop("enrich_score_json", None)
        artifacts.pop("community_review_json", None)
        return artifacts

    monkeypatch.setattr(BathoBundleReader, "get_run_artifacts", without_profile)
    app = _app_for_repo(sample_repo)
    payload = _payload(await _call(app, {"section": "gaps+summary"}))
    assert payload["artifact_sections_available"] is False
    assert payload["meta"]["artifact_sections_available"] is False
    gaps_section = payload["sections"]["gaps"]
    assert gaps_section["gaps"] == []
    assert gaps_section["count"] == 0
    assert gaps_section["total_entities"] == 0
    assert gaps_section["samples_by_gap"] == {}
    assert payload["sections"]["summary"]["gaps_firing"] == []


@pytest.mark.asyncio
async def test_fitness_journal_and_community_worklist(isolated_repo: Path) -> None:
    plugin_dir = isolated_repo / ".batho" / "agent" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "candidate_plan.yaml").write_text(PLUGIN_BODY, encoding="utf-8")

    def _attempt(
        attempt_id: str,
        status: str,
        elapsed: float,
        val_bpb: float,
        *,
        declared_target: str = "taxonomy",
    ) -> dict[str, Any]:
        return {
            "op": ATTEMPT_OP,
            "payload": {
                "attempt_id": attempt_id,
                "iteration": 1,
                "declared_target": declared_target,
                "proposal": {"files": []},
                "inputs": {"ruleset_hashes": {}},
                "cost": {"elapsed_min": elapsed, "llm_calls": 0},
                "decision": {"status": status, "reason": "test"},
                "eval": {"val_bpb": val_bpb, "components": {}},
                "eval_before": {"val_bpb": val_bpb + 1.0},
            },
            "source_file": "test",
            "run_uuid": "",
            "member_digest": None,
            "member_ids": [],
        }

    append_journal_entries(
        isolated_repo,
        [
            _attempt("att_a", "accepted", 2.0, 12.0),
            _attempt("att_b", "rejected", 1.5, 12.5),
            _attempt("att_c", "rejected", 1.0, 12.4),
        ],
    )
    append_journal_entries(
        isolated_repo,
        [
            {
                "op": APPLY_PUBLISHED_OP,
                "payload": {
                    "plugin_hashes": {},
                    "published_files": ["candidate_plan.yaml"],
                    "stripped_files": [],
                    "source": "test",
                },
                "source_file": "test",
                "run_uuid": "",
                "member_digest": None,
                "member_ids": [],
            }
        ],
    )

    app = _app_for_repo(isolated_repo)
    payload = _payload(await _call(app, {"section": "all", "community_limit": 2}))
    assert payload["journal_head"] == 3
    journal = payload["sections"]["journal"]
    assert journal["journal_head"] == 3
    assert journal["published_count"] == 1
    assert journal["budget"]["spent_min"] == 4.5
    assert journal["stall_streak"] == 2
    assert [a["attempt_id"] for a in journal["attempts_tail"]] == ["att_a", "att_b", "att_c"]
    assert journal["best"]["attempt_id"] == "att_a"
    assert payload["journal"] == journal
    assert payload["budget"] == journal["budget"]
    assert payload["stall"]["stall_streak"] == 2

    fitness = payload["sections"]["fitness"]
    assert "rules" in fitness and "plugin_states" in fitness
    rule_keys = [
        (str(rule.get("plugin", "")), str(rule.get("rule", "")))
        for rule in fitness["rules"]
    ]
    assert rule_keys == sorted(rule_keys)
    assert "candidate_plan.yaml" in fitness["plugin_states"]

    communities = payload["sections"]["communities"]
    worklist = communities["community_worklist"]
    assert len(worklist["candidates"]) <= 2
    assert len(worklist["rows"]) <= 2
    assert "summary_rows" not in worklist
    assert "total" not in worklist
    assert worklist["rows"] == sorted(
        worklist["rows"],
        key=lambda row: (-row["entity_count"], row["community_id"]),
    )
    assert all("member_digest" in row for row in worklist["rows"])
    summary = payload["sections"]["summary"]
    assert summary["community_worklist"] == worklist
    assert "best" in summary and "components" in summary


@pytest.mark.asyncio
async def test_no_write_snapshot_and_determinism(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    before = _snapshot(sample_repo)
    first = _payload(
        await _call(
            app,
            {
                "section": "all",
                "include_samples": True,
                "sample_limit": 5,
                "community_limit": 5,
            },
        )
    )
    after = _snapshot(sample_repo)
    assert after == before

    second = _payload(
        await _call(
            app,
            {
                "section": "all",
                "include_samples": True,
                "sample_limit": 5,
                "community_limit": 5,
            },
        )
    )
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


@pytest.mark.asyncio
async def test_validation_errors(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    cases = [
        {"sample_limit": 51},
        {"sample_limit": -1},
        {"community_limit": 201},
        {"community_limit": -1},
        {"section": "summary", "scope": {"bogus": "x"}},
        {"section": "summary", "scope": {"file": "/abs/path.py"}},
    ]
    for args in cases:
        res = await _call(app, args)
        assert res.is_error, args
        assert res.structured_content["error_type"] == "client_error", args


@pytest.mark.asyncio
async def test_profile_registration_and_gating(sample_repo: Path) -> None:
    default_names = {
        tool.name
        for tool in await create_app(
            root=str(sample_repo),
            profile="default",
            disabled_tools=set(),
            sessions_config={"enabled": False},
        ).list_tools()
    }
    assert "batho_refine_plan" not in default_names

    for profile in ("harness", "harness-apply", "all"):
        names = {
            tool.name
            for tool in await create_app(
                root=str(sample_repo),
                profile=profile,
                disabled_tools=set(),
                sessions_config={"enabled": False},
            ).list_tools()
        }
        assert "batho_refine_plan" in names, profile

    gated_app = FastMCP("gated")
    empty_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=gated_app,
    )
    refine_plan_module.register(gated_app, empty_ctx)
    assert await gated_app.list_tools() == []

    allowed_app = FastMCP("allowed")
    allowed_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset({"batho_refine_plan"}),
        app=allowed_app,
    )
    refine_plan_module.register(allowed_app, allowed_ctx)
    registered = await allowed_app.list_tools()
    assert [tool.name for tool in registered] == ["batho_refine_plan"]


@pytest.mark.asyncio
async def test_schema_validates_all_section_payloads(sample_repo: Path) -> None:
    app = _app_for_repo(sample_repo)
    tool = next(
        tool for tool in await app.list_tools() if tool.name == "batho_refine_plan"
    )
    validator = Draft202012Validator(tool.output_schema)
    payload = _payload(
        await _call(
            app,
            {
                "section": "all",
                "scope": {"dir": "app"},
                "include_samples": True,
                "sample_limit": 3,
                "community_limit": 3,
            },
        )
    )
    errors = sorted(validator.iter_errors(payload), key=lambda exc: list(exc.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)
