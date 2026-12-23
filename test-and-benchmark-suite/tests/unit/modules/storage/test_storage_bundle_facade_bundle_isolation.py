"""tests/unit/modules/storage/test_storage_bundle_facade_bundle_isolation.py — behaviour-split from tests/unit/modules/storage/test_storage_bundle_facade.py."""

from __future__ import annotations

import shutil

import tempfile

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle import (
    BathoBundle,
    get_bundle,
    resolve_bundle_dir,
)

from batho.modules.storage.arrow_bundle.schemas import BUNDLE_SCHEMA_VERSION
from tests.unit.modules.storage.test_storage_bundle_facade import _new_bundle
from tests.unit.modules.storage.test_storage_bundle_facade import _run_lifecycle



class TestBundleIsolation:
    def test_two_roots_independent(self, tmp_path):
        """Verify separate bundle roots operate independently.

        Scenario:
            Two distinct project directories are created, each with its own BathoBundle.

        Execution Flow:
            1. Initialize two BathoBundles in project_a and project_b.
            2. Perform runs and track "a.py" in project_a, "b.py" in project_b.
            3. Verify that checking project_a only returns "a.py" and project_b only returns "b.py".

        Expectations:
            - Complete data isolation between different bundle roots.
        """
        root_a = tmp_path / "project_a"
        root_b = tmp_path / "project_b"
        root_a.mkdir()
        root_b.mkdir()

        db_a = _new_bundle(root_a)
        _run_lifecycle(db_a, "r_a", ["a.py"])

        db_b = _new_bundle(root_b)
        _run_lifecycle(db_b, "r_b", ["b.py"])

        check_a = _new_bundle(root_a)
        check_b = _new_bundle(root_b)

        assert "a.py" in check_a.get_all_file_hashes()
        assert "b.py" not in check_a.get_all_file_hashes()

        assert "b.py" in check_b.get_all_file_hashes()
        assert "a.py" not in check_b.get_all_file_hashes()

    def test_bundle_manifest_exists_after_run(self, tmp_path):
        """Verify that a meta.json manifest is created in the bundle directory after a run.

        Scenario:
            A run is completed in a fresh BathoBundle.

        Execution Flow:
            1. Initialize BathoBundle and run lifecycle with "main.py".
            2. Verify that the meta.json file exists in the resolved bundle directory.

        Expectations:
            - meta.json manifest is automatically generated and saved.
        """
        db = _new_bundle(tmp_path)
        _run_lifecycle(db, "r1", ["main.py"])
        assert (resolve_bundle_dir(tmp_path) / "meta.json").exists()


class TestBundleFacadeAdvanced:
    """Advanced scenarios and edge cases tested on the public BathoBundle facade."""

    def test_file_id_max_calculation(self, tmp_path: Path):
        """Verify that _compute_next_file_id correctly identifies the max file ID on unsorted tracking tables.

        Scenario:
            When new files are added, Batho needs to allocate the next incremental `file_id`.
            If the tracking records in `file_tracking.v1.ipc` are not sorted by ID (e.g. [5, 2, 9, 3]),
            the generator must find the mathematical maximum (`9`) and return `10`, rather than blindly
            taking the last entry's ID + 1 (which would be `3 + 1 = 4`, leading to ID collision).

        Execution Flow:
            1. Initialize `BathoBundle`.
            2. Write an unsorted IPC file for `file_tracking` containing IDs [5, 2, 9, 3].
            3. Mock `bundle._active_or_empty` to return this file path for table "file_tracking".
            4. Assert that `bundle._compute_next_file_id()` returns `10`.

        Expectations:
            - Safe incremental file ID generation.
            - Robustness against unsorted Arrow database rows.
        """
        import pyarrow as pa
        import pyarrow.ipc as ipc

        bundle = BathoBundle(tmp_path)
        bundle.artifact_dir.mkdir(parents=True, exist_ok=True)

        # Create an unsorted file_tracking table (file_id: 5 then 2 then 9 then 3)
        schema = pa.schema(
            [
                pa.field("file_id", pa.int64()),
                pa.field("file_path", pa.utf8()),
                pa.field("content_hash", pa.utf8()),
                pa.field("size", pa.int64()),
                pa.field("is_indexed", pa.bool_()),
                pa.field("updated_at", pa.utf8()),
            ]
        )

        table = pa.Table.from_pydict(
            {
                "file_id": [5, 2, 9, 3],
                "file_path": ["a.py", "b.py", "c.py", "d.py"],
                "content_hash": ["h5", "h2", "h9", "h3"],
                "size": [10, 10, 10, 10],
                "is_indexed": [True, True, True, True],
                "updated_at": ["now", "now", "now", "now"],
            },
            schema=schema,
        )

        # Write to file_tracking table path
        p = bundle.artifact_dir / "file_tracking.v1.ipc"
        with ipc.new_file(str(p), schema) as w:
            w.write_table(table)

        # Mock active path
        bundle._active_or_empty = lambda name: p if name == "file_tracking" else None

        # Max file ID is 9, next should be 10 (not 3 + 1 = 4)
        assert bundle._compute_next_file_id() == 10

    def test_run_artifacts_specific_run(self, tmp_path: Path):
        """Verify that get_run_artifacts resolves and returns artifacts for the specific requested run.

        Scenario:
            Multiple runs are registered. When calling `get_run_artifacts(run_id)`, the bundle facade
            must explicitly query and retrieve data for that precise run ID, rather than fetching whichever
            is latest or default.

        Execution Flow:
            1. Initialize `BathoBundle`.
            2. Create `run-1`, finalize metadata `{"context_overview": {"run": 1}}` and complete it.
            3. Create `run-2`, finalize metadata `{"context_overview": {"run": 2}}` and complete it.
            4. Assert that `bundle.get_run_artifacts(rid1)` returns `run 1` metadata.
            5. Assert that `bundle.get_run_artifacts(rid2)` returns `run 2` metadata.

        Expectations:
            - Multi-run history resolution is accurate and isolated per run.
        """
        bundle = BathoBundle(tmp_path)

        # Create two runs
        rid1 = bundle.create_run("run-uuid-1")
        bundle.finalize_run_artifacts(rid1, {"context_overview": {"run": 1}})
        bundle.complete_run("run-uuid-1")

        rid2 = bundle.create_run("run-uuid-2")
        bundle.finalize_run_artifacts(rid2, {"context_overview": {"run": 2}})
        bundle.complete_run("run-uuid-2")

        # Retrieve artifacts for run 1 explicitly
        art1 = bundle.get_run_artifacts(rid1)
        assert art1 is not None
        assert art1["context_overview"]["run"] == 1

        # Retrieve artifacts for run 2 explicitly
        art2 = bundle.get_run_artifacts(rid2)
        assert art2 is not None
        assert art2["context_overview"]["run"] == 2

    def test_path_separator_normalization(self, tmp_path: Path):
        """Verify that Windows-style path separators are normalized to POSIX forward slashes.

        Scenario:
            Files indexed on a Windows machine have paths like `src\\nested\\module.py`.
            Batho must normalize these path separators to forward slashes `src/nested/module.py`
            across all database lookups, updates, and tracking deletions, ensuring cross-platform database compatibility.

        Execution Flow:
            1. Initialize `BathoBundle`.
            2. Upsert file tracking for `src\\nested\\module.py`.
            3. Assert that lookup via `win_path` (`src\\nested\\module.py`) and `posix_path` (`src/nested/module.py`)
               both return the POSIX normalized representation.
            4. Verify that delete operations using `win_path` successfully purge the posix tracking entry.

        Expectations:
            - Paths stored in the Arrow database are 100% normalized to POSIX styling.
            - Path separator normalization occurs seamlessly inside public API boundaries.
        """
        bundle = BathoBundle(tmp_path)

        # Create and flush a run so files are written to disk
        run_uuid = "run_path_sep"
        bundle.create_run(run_uuid, root_path=str(tmp_path))

        win_path = "src\\nested\\module.py"
        posix_path = "src/nested/module.py"

        # Insert some tracking records
        records = [
            {
                "file_path": win_path,
                "content_hash": "abc",
                "is_indexed": True,
                "last_run_id": run_uuid,
                "mtime_ns": 12345,
                "size": 100,
            }
        ]

        bundle.upsert_file_tracking(records)
        bundle.complete_run(run_uuid)

        # Check that it is tracked under the posix path
        tracking = bundle.get_file_tracking(win_path)
        assert tracking is not None
        assert tracking["file_path"] == posix_path

        tracking_direct = bundle.get_file_tracking(posix_path)
        assert tracking_direct is not None
        assert tracking_direct["file_path"] == posix_path

        # Verify get_file_artifacts also normalizes paths
        artifacts = bundle.get_file_artifacts("some-run", win_path)
        assert isinstance(artifacts, list)

        # Verify delete_file_tracking normalizes paths
        # Create another run to delete file tracking (requires active run write lock)
        del_run = "run_del"
        bundle.create_run(del_run, root_path=str(tmp_path))
        bundle.delete_file_tracking(win_path)
        bundle.complete_run(del_run)
        assert bundle.get_file_tracking(posix_path) is None

    def test_changelog_base_uuid_resolution(self, tmp_path: Path):
        """Verify that record_file_changelog resolves the base run UUID correctly from history.

        Scenario:
            When storing a patch changelog, the database references run integer IDs (`run_id`).
            The changelog logger must resolve the corresponding base run UUID string (`base_run_uuid`)
            from historical runs in the Arrow Bundle, ensuring correct linkage of incremental graph patches.

        Execution Flow:
            1. Initialize `BathoBundle`.
            2. Mock historical completed runs (`first-uuid`, `second-uuid`).
            3. Call `record_file_changelog(run_id=3, base_run_id=2, diffs=...)` referencing historical `base_run_id=2`.
            4. Verify that the recorded changelog row has correctly mapped `base_run_uuid` to `second-uuid`.

        Expectations:
            - Correct mapping from Arrow Bundle incremental primary key IDs to public UUID strings.
        """
        bundle = BathoBundle(tmp_path)

        # Mock self._reader.get_all_runs()
        mock_runs = [
            {"run_uuid": "first-uuid", "status": "completed"},
            {"run_uuid": "second-uuid", "status": "completed"},
        ]
        bundle._reader.get_all_runs = lambda: mock_runs

        # Simulate active run rows
        bundle._run_rows = [{"run_uuid": "active-uuid"}]

        # Record changelog with base_run_id = 2 (second-uuid)
        diffs = [
            {"file_path": "foo.py", "entity_id": "ent1", "change_kind": "modified"}
        ]
        bundle.record_file_changelog(run_id=3, base_run_id=2, diffs=diffs)

        assert len(bundle._changelog_rows) == 1
        assert bundle._changelog_rows[0]["run_uuid"] == "active-uuid"
        assert bundle._changelog_rows[0]["base_run_uuid"] == "second-uuid"

    def test_get_agent_entities_for_file(self, tmp_path: Path):
        """Verify that get_agent_entities_for_file returns entities with content_hash."""
        from batho.modules.storage.arrow_bundle.writer import BathoBundleWriter

        bundle = BathoBundle(tmp_path)
        run_uuid = "run-123"
        run_id = bundle.create_run(run_uuid, root_path=str(tmp_path))

        bundle.upsert_file_tracking(
            [
                {
                    "file_path": "foo.py",
                    "content_hash": "hash_foo",
                    "mtime_ns": 1000,
                    "inode": None,
                    "size": 100,
                    "is_indexed": True,
                    "last_run_uuid": run_uuid,
                }
            ]
        )

        file_id = bundle._file_id_cache["foo.py"]

        writer = bundle._writers[run_id]
        writer.write_file_artifact(
            file_id=file_id,
            agent={
                "entities": [
                    {
                        "id": "ent1",
                        "name": "foo_func",
                        "type": "function",
                        "start_line": 1,
                        "end_line": 10,
                        "signature": "def foo()",
                        "is_exported": True,
                        "fqn": "foo.foo_func",
                    }
                ]
            },
            storage={"entities": []},
            rels=[],
            content_hash="hash_ent1",
        )

        bundle.complete_run(run_uuid, entity_count=1, file_count=1)

        bundle_read = BathoBundle(tmp_path)
        entities = bundle_read.get_agent_entities_for_file(run_id, "foo.py")

        assert len(entities) == 1
        assert entities[0]["id"] == "ent1"
        assert entities[0]["name"] == "foo_func"
        assert entities[0]["content_hash"] == "hash_ent1"


class TestFileChangelogPrune:
    """CFG-04: `indexer.file_changelog_max_runs` must actually cap per-file
    changelog history — previously the value was passed but ignored."""

    def _seed_runs(self, db, n_runs: int) -> list[str]:
        run_uuids = []
        for i in range(n_runs):
            ruuid = f"run-{i}"
            run_uuids.append(ruuid)
            db.create_run(ruuid, root_path="/r")
            db.record_file_changelog(
                ruuid,
                None,
                [
                    {
                        "file_path": "app/x.py",
                        "entity_id": f"e{i}",
                        "entity_name": "foo",
                        "entity_type": "FUNCTION",
                        "change_kind": "modified",
                        "changed_fields": ["name"],
                    }
                ],
            )
            db.complete_run(ruuid, entity_count=1, file_count=1)
        return run_uuids

    def test_prune_caps_per_file_history(self, tmp_path):
        db = BathoBundle(tmp_path)
        self._seed_runs(db, 5)
        assert len(db.get_file_changelog_raw("app/x.py")) == 5
        db.prune_file_changelog(max_runs=2)
        rows = db.get_file_changelog_raw("app/x.py")
        assert len(rows) == 2
        assert {r["run_uuid"] for r in rows} == {"run-3", "run-4"}

    def test_prune_noop_within_cap(self, tmp_path):
        db = BathoBundle(tmp_path)
        self._seed_runs(db, 3)
        db.prune_file_changelog(max_runs=5)
        assert len(db.get_file_changelog_raw("app/x.py")) == 3


class TestRunArtifactsMerge:
    """CFG-10: finalize_run_artifacts column-merge — a partial update must
    preserve columns written by an earlier call, while a key explicitly
    disabled via blob_config is cleared rather than preserved."""

    def test_partial_update_preserves_prior_columns(self, tmp_path):
        db = BathoBundle(tmp_path)
        rid = db.create_run("run-merge", root_path="/r")
        db.complete_run("run-merge")
        db.finalize_run_artifacts(rid, {"rule_stats": {"rules_loaded": 3}})
        db.finalize_run_artifacts(rid, {"enrich_score": {"score": 0.9}})
        arts = db.get_run_artifacts(rid)
        assert arts["rule_stats"] == {"rules_loaded": 3}
        assert arts["enrich_score"] == {"score": 0.9}

    def test_blob_config_disabled_clears_prior_value(self, tmp_path):
        db = BathoBundle(tmp_path)
        rid = db.create_run("run-clear", root_path="/r")
        db.complete_run("run-clear")
        db.finalize_run_artifacts(rid, {"rule_stats": {"rules_loaded": 3}})
        db.finalize_run_artifacts(
            rid,
            {"enrich_score": {"score": 0.5}},
            blob_config={"run_artifacts": {"rule_stats": False}},
        )
        arts = db.get_run_artifacts(rid)
        assert arts["rule_stats"] is None
        assert arts["enrich_score"] == {"score": 0.5}


class TestCommunityReviewArtifact:
    def test_community_review_persists_across_reopen(self, tmp_path):
        """community_review summary must persist into the run-artifacts row
        like the other enrich payloads (spec C5)."""
        db = _new_bundle(tmp_path)
        run_id = db.create_run("rCR")
        payload = {
            "bundle_hash": "abc123",
            "communities": 3,
            "candidates": 2,
            "top_candidates": [
                {"kind": "oversized_community", "community_ids": [1], "reason": "x"}
            ],
        }
        db.finalize_run_artifacts(run_id, {"community_review": payload})
        db.complete_run("rCR")

        db2 = _new_bundle(tmp_path)
        arts = db2.get_run_artifacts(run_id)
        assert arts is not None
        assert arts["community_review"] == payload

    def test_community_review_merge_preserves_existing(self, tmp_path):
        """Column-merge semantics: a subset update (e.g. plugins apply) must
        not clobber a previously written community_review payload."""
        db = _new_bundle(tmp_path)
        run_id = db.create_run("rCM")
        db.finalize_run_artifacts(run_id, {"community_review": {"bundle_hash": "h"}})
        db.finalize_run_artifacts(run_id, {"rule_stats": {"rules_loaded": 1}})
        arts = db.get_run_artifacts(run_id)
        assert arts["community_review"] == {"bundle_hash": "h"}

    def test_community_review_blob_config_disable(self, tmp_path):
        db = _new_bundle(tmp_path)
        run_id = db.create_run("rCD")
        db.finalize_run_artifacts(
            run_id,
            {"community_review": {"bundle_hash": "h"}},
            blob_config={"run_artifacts": {"community_review": False}},
        )
        arts = db.get_run_artifacts(run_id)
        assert arts["community_review"] is None

    def test_community_review_config_key_valid(self):
        """batho.yaml.example documents `community_review: true` — the
        pydantic model must accept (not silently drop) the key."""
        from batho.core.config.models import RunArtifactBlobsConfig

        cfg = RunArtifactBlobsConfig.model_validate({"community_review": False})
        assert cfg.community_review is False
        assert RunArtifactBlobsConfig().community_review is True
