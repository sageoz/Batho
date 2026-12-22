"""tests/integration/mcp/test_mcp_merged_refine_plan_validation_errors.py — behaviour-split from tests/integration/mcp/test_mcp_merged_refine_plan.py."""

from __future__ import annotations

import asyncio

import hashlib

import json

import shutil

from pathlib import Path

from tests.support.paths import FIXTURES_ROOT

from typing import Any

import pytest

from fastmcp import FastMCP

from jsonschema import Draft202012Validator

from batho.mcp._support import reader_for_root as _get_reader

from batho.mcp.merged import MergedToolContext

from batho.mcp.merged import refine_plan as refine_plan_module

from batho.mcp.server import create_app

from batho.mcp.status import read_table_or_none as _read_table

from batho.mcp.status import table_rows as _table_rows

from batho.modules.agent_layer import APPLY_PUBLISHED_OP, ATTEMPT_OP

from batho.modules.agent_layer.journal import append_journal_entries

from batho.modules.agent_layer.residuals import (
    RESIDUALS_SCHEMA,
    read_residuals,
    residuals_path,
)

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

from batho.orchestrator.build import BuildOptions, run_build

from batho.orchestrator.refine_loop import candidate_state
from tests.integration.mcp.test_mcp_merged_refine_plan import _app_for_repo
from tests.integration.mcp.test_mcp_merged_refine_plan import _call
from tests.integration.mcp.test_mcp_merged_refine_plan import _make_app
from tests.integration.mcp.test_mcp_merged_refine_plan import _payload
from tests.integration.mcp.test_mcp_merged_refine_plan import _real_entity_ids
from tests.integration.mcp.test_mcp_merged_refine_plan import _snapshot
from tests.integration.mcp.test_mcp_merged_refine_plan import isolated_repo
from tests.integration.mcp.test_mcp_merged_refine_plan import sample_repo

_FIXTURE_REPO = FIXTURES_ROOT / "enrich_repo"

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
    names = {
        tool.name
        for tool in await create_app(
            root=str(sample_repo),
            profile="harness",
            disabled_tools=set(),
            sessions_config={"enabled": False},
        ).list_tools()
    }
    assert "batho_refine_plan" in names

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
