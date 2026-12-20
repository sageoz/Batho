"""Tests for batho_status health blocks (Spec 01 PR-7 / task-44, ST-17)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from batho import __version__
from batho.core.schemas import metadata_is_quarantined
from batho.mcp.metadata import parse_metadata
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.status import (
    metadata_coverage,
    reconcile_counts,
    refinement_status,
    server_status,
)
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

EXISTING_REPO_KEYS = {
    "repo",
    "path",
    "has_artifact",
    "default",
    "run_count",
    "latest_run_uuid",
    "unindexed_files",
    "dangling_edges",
    "watching",
    "watch_mode",
    "sync_state",
    "pending_sync_files",
    "oldest_pending_age_s",
    "last_flush_reason",
    "vcs_op_hold",
    "last_synced",
    "debounce_ms",
}


def _write_sample_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text(
        "from utils import helper\n"
        "\n"
        "def main():\n"
        "    return helper(1)\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper(x):\n"
        "    print(x)\n"
        "    return x\n",
        encoding="utf-8",
    )


@pytest.fixture(scope="module")
def status_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from batho.orchestrator.build import BuildOptions, run_build

    parent = tmp_path_factory.mktemp("status_health")
    root = parent / "sample_repo"
    _write_sample_repo(root)
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Fixture build failed: {result.warnings}"
    return root


def _make_app(tmp_path: Path, repo: Path, *, disabled_tools: set[str] | None = None) -> Any:
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(registry_path=cfg, disabled_tools=set() if disabled_tools is None else disabled_tools)


class _FakeReader:
    def __init__(
        self,
        tables: dict[str, Any],
        manifest: dict[str, Any] | None = None,
    ) -> None:
        self._tables = tables
        self._manifest = manifest or {}

    def _get_table(self, name: str) -> Any:
        value = self._tables.get(name)
        if value is None:
            raise KeyError(name)
        if isinstance(value, Exception):
            raise value
        return value

    def get_manifest(self) -> dict[str, Any]:
        return self._manifest


def _runs_table(
    *,
    run_uuid: str = "run-1",
    entity_count: int = 3,
    rel_count: int = 2,
    file_count: int = 1,
    status: str = "completed",
) -> pa.Table:
    return pa.table({
        "run_uuid": [run_uuid],
        "status": [status],
        "entity_count": pa.array([entity_count], type=pa.int32()),
        "rel_count": pa.array([rel_count], type=pa.int32()),
        "file_count": pa.array([file_count], type=pa.int32()),
    })


def _views_tables(
    *,
    agent_rows: int = 3,
    rel_rows: int = 2,
    file_rows: int = 1,
) -> dict[str, pa.Table]:
    return {
        "agent_views": pa.table({"entity_id": [f"e{i}" for i in range(agent_rows)]}),
        "rels_views": pa.table({"source_id": [f"s{i}" for i in range(rel_rows)]}),
        "file_tracking": pa.table({"file_path": [f"f{i}.py" for i in range(file_rows)]}),
    }


@pytest.mark.asyncio
async def test_status_adds_health_blocks_and_preserves_existing_keys(
    status_repo: Path, tmp_path: Path
) -> None:
    app = _make_app(tmp_path, status_repo)
    res = await app.call_tool("batho_status", {"repo": "sample"})
    assert not getattr(res, "is_error", False)
    sc = res.structured_content

    for key in ("repos", "total", "sticky_default", "resolved_via"):
        assert key in sc
    item = sc["repos"][0]
    assert EXISTING_REPO_KEYS <= set(item)
    assert item["has_artifact"] is True

    assert sc["artifact_schema_version"] == "batho-bundle.v1"
    assert isinstance(sc["generation"], int) and sc["generation"] >= 1

    active = sc["active_tables"]
    assert isinstance(active, list) and active
    names = [entry["table"] for entry in active]
    assert names == sorted(names)
    assert {"agent_views", "rels_views", "runs", "file_tracking"} <= set(names)
    for entry in active:
        assert set(entry) == {"table", "rows"} or "error" in entry
        if "rows" in entry:
            assert isinstance(entry["rows"], int)

    cr = sc["count_reconciliation"]
    assert set(cr) == {"status", "runs_row", "views", "details", "delta", "note"}
    assert cr["status"] in {"ok", "drift", "unverifiable"}
    assert set(cr["details"]) == {"agent_views", "rels_views", "file_tracking"}
    assert set(cr["details"]["agent_views"]) == {
        "rows", "unique_entities", "duplicate_rows",
    }
    if cr["status"] != "unverifiable":
        assert set(cr["runs_row"]) == {
            "run_uuid", "entity_count", "rel_count", "file_count",
        }
        assert set(cr["views"]) == {"agent_views", "rels_views", "file_tracking"}
        assert set(cr["delta"]) == {"entities", "relationships", "files"}
        for value in cr["delta"].values():
            assert isinstance(value, int)
        assert cr["details"]["agent_views"]["rows"] == cr["views"]["agent_views"]
        assert (
            cr["details"]["agent_views"]["unique_entities"]
            + cr["details"]["agent_views"]["duplicate_rows"]
            == cr["views"]["agent_views"]
        )
    assert isinstance(cr["note"], str)

    cov = sc["metadata_coverage"]
    assert set(cov) == {
        "rows_total", "rows_scanned", "keys", "coverage_pct", "gaps",
    }
    assert isinstance(cov["rows_total"], int)
    assert isinstance(cov["rows_scanned"], int)
    assert 0 <= cov["rows_scanned"] <= cov["rows_total"]
    assert set(cov["gaps"]) == {
        "missing_domain", "missing_category",
        "unquarantined_noise", "pending_stubs",
        "pending_stubs_unquarantined",
    }
    keys = [entry["key"] for entry in cov["keys"]]
    assert keys == sorted(keys)
    assert list(cov["coverage_pct"]) == sorted(cov["coverage_pct"])
    for entry in cov["keys"]:
        assert set(entry) == {"key", "count", "coverage_pct"}
        expected_pct = (
            round(entry["count"] / cov["rows_scanned"] * 100, 1)
            if cov["rows_scanned"] else 0.0
        )
        assert entry["coverage_pct"] == expected_pct
        assert cov["coverage_pct"][entry["key"]] == expected_pct

    refinement = sc["refinement"]
    assert set(refinement) == {
        "enabled", "mode", "unattended_enabled", "journal_head",
    }
    assert isinstance(refinement["enabled"], bool)
    assert isinstance(refinement["mode"], str)
    assert isinstance(refinement["unattended_enabled"], bool)
    assert isinstance(refinement["journal_head"], int)

    assert sc["server"] == {
        "version": __version__,
        "tool_count": 29,
        "transport": "stdio",
    }


def test_reconcile_counts_ok_drift_and_unverifiable() -> None:
    ok_reader = _FakeReader(
        {"runs": _runs_table(), **_views_tables()},
    )
    ok = reconcile_counts(ok_reader)
    assert ok["status"] == "ok"
    assert ok["delta"] == {"entities": 0, "relationships": 0, "files": 0}
    assert ok["runs_row"]["run_uuid"] == "run-1"

    # Latest completed run wins; a later failed run is ignored.
    failed_tail = pa.concat_tables([
        _runs_table(run_uuid="run-1", entity_count=3, rel_count=2, file_count=1),
        _runs_table(
            run_uuid="run-failed",
            entity_count=99,
            rel_count=99,
            file_count=99,
            status="failed",
        ),
    ])
    drift_reader = _FakeReader(
        {"runs": failed_tail, **_views_tables(agent_rows=4, rel_rows=2, file_rows=1)},
    )
    drift = reconcile_counts(drift_reader)
    assert drift["status"] == "drift"
    assert drift["delta"] == {"entities": 1, "relationships": 0, "files": 0}
    assert "+1" in drift["note"]
    assert drift["runs_row"]["entity_count"] == 3

    missing_runs = _FakeReader(_views_tables())
    unverifiable_runs = reconcile_counts(missing_runs)
    assert unverifiable_runs["status"] == "unverifiable"
    assert unverifiable_runs["runs_row"] is None
    assert unverifiable_runs["delta"] is None

    missing_views = _FakeReader({
        "runs": _runs_table(),
        "agent_views": pa.table({}),
        "rels_views": _views_tables()["rels_views"],
        "file_tracking": _views_tables()["file_tracking"],
    })
    unverifiable_views = reconcile_counts(missing_views)
    assert unverifiable_views["status"] == "unverifiable"
    assert unverifiable_views["views"]["agent_views"] is None
    assert unverifiable_views["delta"] is None
    assert "agent_views" in unverifiable_views["note"]


@pytest.mark.asyncio
async def test_status_tool_surfaces_drift_delta(
    status_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_app(tmp_path, status_repo)
    baseline = (await app.call_tool("batho_status", {"repo": "sample"})).structured_content
    baseline_cr = baseline["count_reconciliation"]
    assert baseline_cr["status"] in {"ok", "drift"}

    original = BathoBundleReader._get_table

    def _drift_get_table(self: BathoBundleReader, name: str) -> pa.Table:
        table = original(self, name)
        if name == "runs" and table.num_rows:
            rows = table.to_pylist()
            for row in rows:
                if str(row.get("status") or "") == "completed":
                    row["entity_count"] = int(row["entity_count"]) - 7
            return pa.Table.from_pylist(rows, schema=table.schema)
        return table

    monkeypatch.setattr(BathoBundleReader, "_get_table", _drift_get_table)
    drifted = (await app.call_tool("batho_status", {"repo": "sample"})).structured_content
    cr = drifted["count_reconciliation"]
    assert cr["status"] == "drift"
    assert cr["delta"]["entities"] == baseline_cr["delta"]["entities"] + 7
    assert cr["delta"]["relationships"] == baseline_cr["delta"]["relationships"]
    assert cr["delta"]["files"] == baseline_cr["delta"]["files"]
    assert "drift" in cr["note"].lower() or "+7" in cr["note"]


@pytest.mark.asyncio
async def test_metadata_coverage_matches_profile_entities_and_reader(
    status_repo: Path, tmp_path: Path
) -> None:
    app = _make_app(tmp_path, status_repo)
    sc = (await app.call_tool("batho_status", {"repo": "sample"})).structured_content
    cov = sc["metadata_coverage"]

    reader = BathoBundleReader(status_repo / ".batho" / "artifact")
    rows = reader._get_table("agent_views").to_pylist()
    expected_total = len(rows)
    scanned = 0
    domain = 0
    category = 0
    key_counts: dict[str, int] = {}
    for row in rows:
        meta = parse_metadata(row.get("metadata_json"))
        if meta.get("bsg.domain"):
            domain += 1
        if meta.get("bsg.category"):
            category += 1
        if metadata_is_quarantined(meta):
            continue
        scanned += 1
        for key in meta:
            if isinstance(key, str) and key.startswith("bsg."):
                key_counts[key] = key_counts.get(key, 0) + 1

    assert cov["rows_total"] == expected_total
    assert cov["rows_scanned"] == scanned
    assert cov["gaps"]["missing_domain"] == expected_total - domain
    assert cov["gaps"]["missing_category"] == expected_total - category
    for key in ("bsg.category", "bsg.domain"):
        expected_count = key_counts.get(key, 0)
        entry = next(k for k in cov["keys"] if k["key"] == key)
        assert entry["count"] == expected_count
        expected_pct = round(expected_count / scanned * 100, 1) if scanned else 0.0
        assert cov["coverage_pct"][key] == expected_pct

        profile = await app.call_tool(
            "profile_entities",
            {
                "repo": "sample",
                "group_by": "type",
                "metadata_filters": [{"key": key, "op": "exists"}],
            },
        )
        assert not getattr(profile, "is_error", False)
        assert profile.structured_content["total_matched"] == expected_count


def test_metadata_coverage_excludes_quarantined_by_default() -> None:
    rows_meta = [
        {"bsg.category": "SOURCE", "bsg.domain": "core"},
        {"bsg.category": "TEST", "bsg.noise": True},
        {"bsg.domain": "core", "stub_resolution_state": "pending"},
    ]
    table = pa.table({
        "entity_id": ["e1", "e2", "e3"],
        "entity_type": ["FUNCTION", "FUNCTION", "EXTERNAL_SYMBOL"],
        "file_id": [1, 1, 1],
        "metadata_json": [json.dumps(m) if m else None for m in rows_meta],
    })
    reader = _FakeReader({"agent_views": table})
    cov = metadata_coverage(reader)
    assert cov["rows_total"] == 3
    assert cov["rows_scanned"] == 2
    assert cov["coverage_pct"]["bsg.category"] == 50.0
    assert cov["coverage_pct"]["bsg.domain"] == 100.0
    assert cov["gaps"]["missing_category"] == 1
    assert cov["gaps"]["missing_domain"] == 1
    assert cov["gaps"]["pending_stubs"] == 1
    assert cov["gaps"]["pending_stubs_unquarantined"] == 1

    included = metadata_coverage(reader, include_quarantined=True)
    assert included["rows_scanned"] == 3
    assert included["coverage_pct"]["bsg.category"] == 66.7
    assert included["gaps"]["pending_stubs"] == 1
    assert included["gaps"]["pending_stubs_unquarantined"] == 1


def test_metadata_coverage_pending_stubs_includes_quarantined() -> None:
    rows_meta = [
        {"stub_resolution_state": "pending", "bsg.quarantined": True},
        {"stub_resolution_state": "pending"},
        {"stub_resolution_state": "resolved"},
    ]
    table = pa.table({
        "entity_id": ["unresolved:a", "unresolved:b", "unresolved:c"],
        "entity_type": ["EXTERNAL_SYMBOL", "EXTERNAL_SYMBOL", "EXTERNAL_SYMBOL"],
        "file_id": [1, 1, 1],
        "metadata_json": [json.dumps(m) for m in rows_meta],
    })
    reader = _FakeReader({"agent_views": table})
    cov = metadata_coverage(reader)
    # Pending stubs count every pending stub row (matches graph_overview
    # stub_states.pending); quarantine only filters the actionable subset.
    assert cov["gaps"]["pending_stubs"] == 2
    assert cov["gaps"]["pending_stubs_unquarantined"] == 1
    assert cov["rows_scanned"] == 2

    included = metadata_coverage(reader, include_quarantined=True)
    assert included["gaps"]["pending_stubs"] == 2
    assert included["gaps"]["pending_stubs_unquarantined"] == 1
    assert included["rows_scanned"] == 3


def test_reconcile_counts_uses_unique_entity_ids() -> None:
    agent = pa.table({"entity_id": ["e1", "e1", "e2", "e3"]})
    reader = _FakeReader({
        "runs": _runs_table(entity_count=3, rel_count=2, file_count=1),
        "agent_views": agent,
        "rels_views": _views_tables()["rels_views"],
        "file_tracking": _views_tables()["file_tracking"],
    })
    result = reconcile_counts(reader)
    assert result["status"] == "ok"
    assert result["views"]["agent_views"] == 4
    assert result["details"]["agent_views"] == {
        "rows": 4,
        "unique_entities": 3,
        "duplicate_rows": 1,
    }
    assert result["delta"] == {"entities": 0, "relationships": 0, "files": 0}

    drifted_reader = _FakeReader({
        "runs": _runs_table(entity_count=2, rel_count=2, file_count=1),
        "agent_views": agent,
        "rels_views": _views_tables()["rels_views"],
        "file_tracking": _views_tables()["file_tracking"],
    })
    drifted = reconcile_counts(drifted_reader)
    assert drifted["status"] == "drift"
    assert drifted["delta"]["entities"] == 1
    assert drifted["details"]["agent_views"]["duplicate_rows"] == 1


@pytest.mark.asyncio
async def test_refinement_block_flags_config_and_journal(
    status_repo: Path, tmp_path: Path
) -> None:
    repo = tmp_path / "ref_repo"
    shutil.copytree(status_repo, repo)
    (repo / "batho.yaml").write_text(
        "refinement_loop:\n"
        "  mode: apply\n"
        "  unattended_enabled: true\n",
        encoding="utf-8",
    )
    journal_dir = repo / ".batho" / "agent"
    journal_dir.mkdir(parents=True, exist_ok=True)
    (journal_dir / "journal.jsonl").write_text(
        json.dumps({
            "schema": "batho.agent_journal.v1",
            "op": "attempt",
            "payload": {"attempt_id": "a1"},
        }) + "\n",
        encoding="utf-8",
    )

    app = _make_app(tmp_path, repo)
    sc = (await app.call_tool("batho_status", {"repo": "sample"})).structured_content
    refinement = sc["refinement"]
    assert refinement == {
        "enabled": True,
        "mode": "shadow",
        "unattended_enabled": False,
        "journal_head": 1,
    }
    assert "pending_candidates" not in refinement


def test_refinement_status_honors_enabled_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "batho.core.config.loader.get_config_with_root",
        lambda _root: {
            "refinement_loop": {
                "enabled": False,
                "mode": "shadow",
                "unattended_enabled": False,
            }
        },
    )
    assert refinement_status(tmp_path) == {
        "enabled": False,
        "mode": "shadow",
        "unattended_enabled": False,
        "journal_head": 0,
    }


def test_server_status_helper() -> None:
    assert server_status("1.2.3", 27, "stdio") == {
        "version": "1.2.3",
        "tool_count": 27,
        "transport": "stdio",
    }
    assert server_status("1.2.3", 0)["transport"] == "stdio"


@pytest.mark.asyncio
async def test_server_block_reflects_effective_tool_count(
    status_repo: Path, tmp_path: Path
) -> None:
    app = _make_app(
        tmp_path, status_repo, disabled_tools={"batho_gc", "batho_build"},
    )
    sc = (await app.call_tool("batho_status", {"repo": "sample"})).structured_content
    assert sc["server"]["version"] == __version__
    assert sc["server"]["tool_count"] == 27
    assert sc["server"]["transport"] == "stdio"


@pytest.mark.asyncio
async def test_legacy_artifact_degrades_additive_blocks(
    status_repo: Path, tmp_path: Path
) -> None:
    legacy = tmp_path / "legacy_repo"
    shutil.copytree(status_repo, legacy)
    meta_path = legacy / ".batho" / "artifact" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    removed = []
    for key in ("runs", "agent_views", "workspace_manifests"):
        filename = meta.get("active_files", {}).pop(key, None)
        if filename:
            removed.append(filename)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    for filename in removed:
        path = legacy / ".batho" / "artifact" / filename
        if path.exists():
            path.unlink()

    app = _make_app(tmp_path, legacy)
    res = await app.call_tool("batho_status", {"repo": "sample"})
    assert not getattr(res, "is_error", False)
    sc = res.structured_content
    assert sc["total"] == 1
    assert EXISTING_REPO_KEYS <= set(sc["repos"][0])
    assert sc["artifact_schema_version"] == "batho-bundle.v1"

    active_names = {entry["table"] for entry in sc["active_tables"]}
    assert "runs" not in active_names
    assert "agent_views" not in active_names
    assert "workspace_manifests" not in active_names

    cr = sc["count_reconciliation"]
    assert cr["status"] == "unverifiable"
    assert cr["runs_row"] is None
    assert cr["delta"] is None
    assert cr["views"]["agent_views"] is None
    assert cr["note"]

    cov = sc["metadata_coverage"]
    assert cov["rows_total"] == 0
    assert cov["rows_scanned"] == 0
    assert cov["keys"] == []
    assert cov["coverage_pct"] == {}
    assert set(cov["gaps"]) == {
        "missing_domain", "missing_category",
        "unquarantined_noise", "pending_stubs",
        "pending_stubs_unquarantined",
    }


@pytest.mark.asyncio
async def test_status_no_artifact_degrades_health_blocks(
    status_repo: Path, tmp_path: Path
) -> None:
    unbuilt = tmp_path / "unbuilt_repo"
    _write_sample_repo(unbuilt)
    cfg = tmp_path / "no-artifact-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(unbuilt))
    app = create_app(registry_path=cfg, disabled_tools=set())

    res = await app.call_tool("batho_status", {"repo": "sample"})
    assert not getattr(res, "is_error", False)
    sc = res.structured_content
    assert sc["repos"][0]["has_artifact"] is False
    assert sc["active_tables"] == []
    assert sc["count_reconciliation"]["status"] == "unverifiable"
    assert sc["metadata_coverage"]["rows_total"] == 0
    assert sc["server"]["tool_count"] == 29


@pytest.mark.asyncio
async def test_status_is_read_only_and_deterministic(
    status_repo: Path, tmp_path: Path
) -> None:
    app = _make_app(tmp_path, status_repo)

    def _snapshot() -> dict[str, tuple[int, int]]:
        return {
            str(path.relative_to(status_repo)): (
                path.stat().st_size,
                path.stat().st_mtime_ns,
            )
            for path in sorted(status_repo.rglob("*"))
            if path.is_file()
        }

    before = _snapshot()
    first = await app.call_tool("batho_status", {"repo": "sample"})
    second = await app.call_tool("batho_status", {"repo": "sample"})
    after = _snapshot()

    assert before == after
    assert not getattr(first, "is_error", False)
    assert json.dumps(first.structured_content, sort_keys=True) == json.dumps(
        second.structured_content, sort_keys=True
    )
