"""ARCH-TOOL-007: knowledge_base_ingest silent parse failures must log, and
dead config fields (batho.work_dir, ingest.workers) must be removed."""

from __future__ import annotations

import dataclasses
import importlib.util
import logging
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts" / "knowledge_base_ingest.py"


def _load():
    spec = importlib.util.spec_from_file_location("kb_ingest_t007", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dead_config_fields_removed(tmp_path: Path) -> None:
    mod = _load()
    assert "work_dir" not in {f.name for f in dataclasses.fields(mod.BathoConfig)}
    assert "workers" not in {f.name for f in dataclasses.fields(mod.IngestConfig)}

    cfg_yaml = tmp_path / "kb.yaml"
    cfg_yaml.write_text(
        "batho:\n"
        "  work_dir: /tmp/ignored\n"
        "  force_reload: true\n"
        "ingest:\n"
        "  workers: 16\n"
        "  dry_run: false\n",
        encoding="utf-8",
    )
    cfg = mod.KBIngestConfig.from_yaml(cfg_yaml)
    assert cfg.batho.force_reload is True
    assert not hasattr(cfg.batho, "work_dir")
    assert not hasattr(cfg.ingest, "workers")


def test_corrupt_json_fields_log_debug_and_degrade(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    mod = _load()
    import batho.modules.storage.arrow_bundle.manager as manager_mod
    import batho.modules.storage.arrow_bundle.reader as reader_mod

    class FakeManager:
        def __init__(self, bundle_dir):
            pass

        def load_manifest(self):
            return {"generation": 3, "last_run_uuid": "run-1"}

    class FakeReader:
        def __init__(self, bundle_dir):
            pass

        def get_all_runs(self):
            return [
                {
                    "run_uuid": "run-1",
                    "git_commit": None,
                    "git_branch": None,
                    "entity_count": 0,
                    "rel_count": 1,
                    "file_count": 1,
                    "started_at": "2026-01-01T00:00:00Z",
                    "completed_at": None,
                }
            ]

        def get_run_artifacts(self, run_uuid):
            return {
                "context_overview_json": "{bad context",
                "structural_json": "[bad structural",
            }

        def get_all_file_tracking(self):
            return {
                "a.py": {
                    "file_id": 1,
                    "content_hash": "h",
                    "size": 2,
                    "is_indexed": True,
                    "encoding": "utf-8",
                    "updated_at": "t",
                }
            }

        def get_file_artifacts_by_id(self, file_id, include_storage=False):
            return {
                "storage_view": [],
                "agent_view": [],
                "rels_view": [
                    {
                        "source_id": "a",
                        "target_id": "b",
                        "relation_type": "CALLS",
                        "metadata_json": "{bad metadata",
                    }
                ],
            }

    monkeypatch.setattr(manager_mod, "BathoBundleManager", FakeManager)
    monkeypatch.setattr(reader_mod, "BathoBundleReader", FakeReader)
    caplog.set_level(logging.DEBUG, logger="kb_ingest")

    data = mod.BathoExtractor(
        bundle_dir=tmp_path / "bundle",
        repo_root=tmp_path,
    ).extract(tmp_path / "artifact.batho")

    assert data.run.run_uuid == "run-1"
    assert data.run.context_overview is None
    assert data.run.structural_metrics is None
    assert data.relationships[0].metadata == {}

    messages = [record.getMessage() for record in caplog.records]
    assert any("context_overview" in m for m in messages), messages
    assert any("structural" in m for m in messages), messages
    assert any("metadata" in m for m in messages), messages
