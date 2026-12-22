"""ARCH-TOOL-002: knowledge_base_ingest must populate stats.errors and
exit non-zero on partial upload failures."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts" / "knowledge_base_ingest.py"


def _load():
    spec = importlib.util.spec_from_file_location("kb_ingest_t002", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _patch_failing_backends(mod, tmp_path: Path):
    artifact = tmp_path / "artifact.batho"
    artifact.write_bytes(b"fake-artifact")

    entity = mod.ExtractedEntity(
        entity_id="e1",
        file_id=1,
        file_path="a.py",
        name="fn",
        entity_type="FUNCTION",
        start_line=1,
        end_line=2,
        signature="def fn()",
        fqn="a.fn",
        is_exported=True,
        content_hash="h",
    )
    rel = mod.ExtractedRelationship(
        source_id="e1",
        target_id="e2",
        relation_type="CALLS",
        metadata={},
        file_id=1,
    )
    run = mod.ExtractedRun(
        run_uuid="run-1",
        git_commit=None,
        git_branch=None,
        root_path=str(tmp_path),
        entity_count=1,
        rel_count=1,
        file_count=1,
        started_at="2026-01-01T00:00:00Z",
        completed_at=None,
    )
    data = mod.BathoExtractedData(
        run=run,
        entities=[entity],
        relationships=[rel],
        files=[],
        repo_label="repo",
        artifact_path=artifact,
    )

    class FakeLoader:
        def __init__(self, artifact_path, repo_root, force=False):
            self.artifact_path = artifact_path

        def load(self):
            return tmp_path / "bundle"

    class FakeExtractor:
        def __init__(self, bundle_dir, repo_root, repo_label="", include_storage=False):
            pass

        def extract(self, artifact_path):
            return data

    class FailingGraphClient:
        def __init__(self, cfg):
            pass

        def ensure_graph(self, repo_label):
            pass

        def upsert_nodes_batch(self, nodes):
            raise RuntimeError("graph nodes down")

        def upsert_edges_batch(self, edges):
            raise RuntimeError("graph edges down")

        def close(self):
            pass

    class FailingVectorClient:
        def __init__(self, cfg):
            pass

        def ensure_collection(self):
            pass

        def embed_texts(self, texts):
            raise RuntimeError("embedding endpoint down")

        def upsert_vectors_batch(self, **kwargs):
            raise AssertionError("must not be reached when embedding failed")

        def close(self):
            pass

    class FailingObjectClient:
        def __init__(self, cfg):
            pass

        def ensure_bucket(self):
            pass

        def upload_artifact(self, *args, **kwargs):
            raise RuntimeError("s3 artifact upload down")

        def upload_manifest(self, *args, **kwargs):
            raise RuntimeError("s3 manifest upload down")

    mod.BathoLoader = FakeLoader
    mod.BathoExtractor = FakeExtractor
    mod.GraphDBClient = FailingGraphClient
    mod.VectorDBClient = FailingVectorClient
    mod.ObjectStoreClient = FailingObjectClient
    return artifact


def test_upload_failures_populate_stats_errors(tmp_path: Path) -> None:
    mod = _load()
    artifact = _patch_failing_backends(mod, tmp_path)

    cfg = mod.KBIngestConfig()
    stats = mod.KnowledgeBaseIngestor(cfg).run(artifact, tmp_path)

    assert stats.errors, "upload failures were not recorded in stats.errors"
    joined = "\n".join(stats.errors).lower()
    assert "node" in joined and "graph" in joined
    assert "edge" in joined
    assert "vector" in joined
    assert "artifact" in joined
    assert "manifest" in joined


def test_main_exits_2_on_partial_failure(tmp_path: Path) -> None:
    mod = _load()
    artifact = _patch_failing_backends(mod, tmp_path)

    rc = mod.main(
        [
            "--artifact",
            str(artifact),
            "--repo-root",
            str(tmp_path),
        ]
    )
    assert rc == 2
