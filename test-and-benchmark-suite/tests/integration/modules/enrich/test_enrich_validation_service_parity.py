"""tests/integration/modules/enrich/test_enrich_validation_service_parity.py.

CLI/MCP/shared-service validation parity — split out of the unit-level
fixture-gate module because it boots a full MCP app and dry-run applies
(integration-weight, exceeds the 5s unit budget).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from batho.modules.enrich.fixture_gate import validate_plugin_batch
from batho.modules.enrich.plugin_validation import validate_plugin_paths
from tests.unit.modules.enrich.test_enrich_fixture_gate_inline import (
    ARTIFACT_BROAD,
    ARTIFACT_HITTING,
    ARTIFACT_ZERO_HIT,
    _gate_core,
    _validate_ns,
)


class TestValidationServiceParity:
    @pytest.mark.asyncio
    async def test_cli_refine_apply_and_shared_service_parity(
        self, tmp_path: Path, capsys
    ):
        from batho.cli.plugins import _cmd_validate
        from batho.mcp.registry import RepoRegistry
        from batho.mcp.server import create_app
        from tests.support.artifacts import seed_multi_artifact as _seed_multi_artifact

        repo = (tmp_path / "repo").resolve()
        repo.mkdir()
        _seed_multi_artifact(repo)
        plugin_dir = repo / ".batho" / "agent" / "plugins"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        plugin_path = plugin_dir / "candidate.yaml"

        registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
        registry.add("parity", str(repo))
        app = create_app(registry_path=registry.config_path, disabled_tools=set())

        cases = [
            ("valid", ARTIFACT_HITTING, True, False),
            ("broad", ARTIFACT_BROAD, False, False),
            ("zero_hit", ARTIFACT_ZERO_HIT, True, True),
        ]
        for label, body, expected_passed, expect_warnings in cases:
            plugin_path.write_text(body, encoding="utf-8")
            capsys.readouterr()
            cli_code = _cmd_validate(
                _validate_ns(path=plugin_path, root=repo, json=True)
            )
            cli_payload = json.loads(capsys.readouterr().out)
            cli_entry = cli_payload["files"][0]

            path_results = validate_plugin_paths([plugin_path], repo)
            content_results = validate_plugin_batch(
                [(plugin_path.as_posix(), body)], repo
            )

            assert cli_code == (0 if expected_passed else 1), label
            assert (
                cli_entry["valid"]
                == path_results[0]["valid"]
                == content_results[0]["valid"]
            )
            assert path_results[0]["plugin_file"] == cli_entry["plugin_file"]
            assert (
                _gate_core(cli_entry["gate"])
                == _gate_core(path_results[0]["gate"])
                == _gate_core(content_results[0]["fixture_result"])
            )
            assert content_results[0]["gate"] == content_results[0]["fixture_result"]

            res = await app.call_tool(
                "batho_refine_apply", {"repo": "parity", "dry_run": True}
            )
            structured = res.structured_content
            validation = structured["validation"]
            assert validation["validated_files"] == 1, label
            assert validation["passed"] is expected_passed, label
            assert res.is_error is (not expected_passed), label
            if expect_warnings:
                assert validation["warnings"], label
            else:
                assert validation["warnings"] == [], label
            if not expected_passed:
                assert validation["errors"], label
