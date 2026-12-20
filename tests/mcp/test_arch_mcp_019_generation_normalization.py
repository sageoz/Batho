"""ARCH-MCP-019: artifact_generation normalizes to canonical integer."""

from __future__ import annotations

from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from batho.core.config.models import McpSessionsConfig
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.sessions import SessionService, local_principal
from batho.mcp.tools import _REFINE_META_SCHEMA
from batho.modules.storage.arrow_bundle import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.orchestrator.build import BuildOptions, run_build


def _service(tmp_path: Path) -> SessionService:
    return SessionService(
        config=McpSessionsConfig(store_path=str(tmp_path / "sessions.db")),
        root=tmp_path,
    )


def test_arch_mcp_019_schema_declares_integer_generation() -> None:
    prop = _REFINE_META_SCHEMA["properties"]["artifact_generation"]
    types = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
    assert "integer" in types
    assert "string" not in types


def test_arch_mcp_019_session_record_normalizes_int_and_warns_on_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import batho.mcp.sessions as sessions_mod

    warnings: list[tuple[str, dict]] = []

    class _FakeLogger:
        def warning(self, event: str, **kwargs):
            warnings.append((event, kwargs))

        def debug(self, *args, **kwargs):
            return None

        def info(self, *args, **kwargs):
            return None

    monkeypatch.setattr(sessions_mod, "LOGGER", _FakeLogger())

    service = _service(tmp_path)
    principal = local_principal()
    sid = service.start(principal).snapshot.session_id

    snap = service.record_tool_call(
        principal, sid, "search_entities", result_meta={"artifact_generation": "7"}
    )
    assert snap.observed_artifact_generation == 7
    assert warnings == []

    sid2 = service.start(principal).snapshot.session_id
    dropped = service.record_tool_call(
        principal,
        sid2,
        "refine_report",
        result_meta={"artifact_generation": "build_20261220_abc"},
    )
    assert dropped.observed_artifact_generation is None
    assert len(warnings) == 1
    event, _payload = warnings[0]
    assert "generation" in event


@pytest.mark.asyncio
async def test_arch_mcp_019_refine_report_emits_int_generation_observed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    result = run_build(BuildOptions(root=repo, force_full=True, max_workers=1))
    assert result.success, result.warnings

    registry = RepoRegistry(config_path=tmp_path / "mcp-repos.json")
    registry.add("sample", str(repo))
    service = _service(tmp_path)
    app = create_app(
        root=str(tmp_path),
        registry_path=registry.config_path,
        disabled_tools=set(),
        session_service=service,
    )
    principal = local_principal()
    started = await app.call_tool("batho_session", {"action": "start", "repo": "sample"})
    sid = started.structured_content["session"]["session_id"]

    res = await app.call_tool("refine_report", {"repo": "sample"})

    assert not res.is_error, res.content[0].text
    meta = res.structured_content["meta"]
    generation = BathoBundleReader(resolve_bundle_dir(repo)).get_manifest()["generation"]
    assert isinstance(generation, int)
    assert meta["artifact_generation"] == generation
    Draft202012Validator(_REFINE_META_SCHEMA).validate(meta)
    assert isinstance(meta.get("latest_run_uuid"), str)
    assert isinstance(meta.get("reported_run_uuid"), str)

    snap = service.snapshot(principal, sid)
    assert snap.observed_artifact_generation == generation
