"""Unit coverage for batho export rendering, filters, and error paths."""

from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType, FileSnapshot
from batho.modules.compression.bsg_map import BSGMap
from batho.orchestrator import export as export_mod
from batho.orchestrator.export import ExportOptions


def _entity(name: str, file: str, *, category: str | None = None) -> Entity:
    metadata = {"bsg.category": category} if category else {}
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=file,
        start_line=1,
        end_line=2,
        metadata=metadata,
    )


def _sample_map() -> BSGMap:
    by_file = {
        "src/a.py": [_entity("a", "src/a.py", category="source")],
        "tests/test_a.py": [_entity("test_a", "tests/test_a.py")],
        "docs/readme.md": [_entity("readme", "docs/readme.md")],
        "config/app.yaml": [_entity("cfg", "config/app.yaml")],
        "deploy/main.tf": [_entity("deploy", "deploy/main.tf")],
        "misc/custom.py": [_entity("custom", "misc/custom.py", category="custom")],
    }
    snapshot = FileSnapshot(
        file_path="binary.dat",
        file_hash="h",
        file_size=1,
        encoding="utf-8",
        entity_ids=[],
        gap_sections=[],
    )
    return BSGMap(
        _root="/repo",
        _by_file=by_file,
        _dependencies={
            "src/a.py": ["src/b.py"],
            "tests/test_a.py": ["src/a.py"],
        },
        _relationships=[
            SimpleNamespace(to_dict=lambda: {"id": "r1", "type": "CALLS"}),
            {"id": "r2", "type": "IMPORTS"},
        ],
        _opaque_snapshots={"binary.dat": snapshot},
    )


def test_file_category_heuristics_and_metadata() -> None:
    assert export_mod._resolve_file_category(
        "x.py", [_entity("x", "x.py", category="config")]
    ) == "CONFIG"
    assert export_mod._resolve_file_category("tests/test_x.py", []) == "TEST"
    assert export_mod._resolve_file_category("settings/app.yml", []) == "CONFIG"
    assert export_mod._resolve_file_category("docs/guide.md", []) == "DOC"
    assert export_mod._resolve_file_category("deploy/main.tf", []) == "INFRA"
    assert export_mod._resolve_file_category("src/app.py", []) == "SOURCE"


def test_apply_filters_pattern_category_and_dependency_pruning() -> None:
    bsg = _sample_map()
    assert export_mod._apply_filters(bsg, None, "all") is bsg
    pattern_filtered = export_mod._apply_filters(bsg, "src/*", "all")
    assert set(pattern_filtered.by_file) == {"src/a.py"}
    assert pattern_filtered.dependencies == {"src/a.py": ["src/b.py"]}
    category_filtered = export_mod._apply_filters(bsg, None, "source")
    assert set(category_filtered.by_file) == {"src/a.py"}
    assert category_filtered.dependencies == {"src/a.py": ["src/b.py"]}
    custom = export_mod._apply_filters(bsg, None, "custom")
    assert set(custom.by_file) == {"misc/custom.py"}


def test_view_generators_and_relationship_injection() -> None:
    bsg = _sample_map()
    symbols = export_mod._generate_symbols_view(bsg)
    assert symbols["view_type"] == "symbols"
    assert symbols["symbol_count"] == 6
    deps = export_mod._generate_dependencies_view(bsg)
    assert deps["view_type"] == "dependencies"
    assert deps["dependency_edge_count"] == 2
    assert deps["dependencies"][0]["file"] == "src/a.py"
    rels = export_mod._generate_relationships_view(bsg)
    assert rels["relationship_count"] == 2
    assert rels["relationships"][0]["id"] == "r1"
    assert export_mod._serialize({"b": 1, "a": 2}, "json") == '{"a": 2, "b": 1}'
    assert "\n" in export_mod._serialize({"a": 1}, "pretty")

    options = ExportOptions(root=Path("/repo"), include_relationships=True)
    for view in ("storage", "agent", "overview", "files"):
        data = export_mod._generate_view(bsg, view, options)
        assert "relationships" in data
        assert data["relationship_count"] == 2
    assert export_mod._generate_view(bsg, "rel", options)["view_type"] == "rel"
    with pytest.raises(ValueError, match="baseline"):
        export_mod._generate_view(bsg, "delta", options)
    with pytest.raises(ValueError, match="Unhandled"):
        export_mod._generate_view(bsg, "unknown", options)


def test_delta_view_success_and_validation(tmp_path: Path) -> None:
    current = _sample_map()
    baseline_path = tmp_path / "baseline.json"
    baseline_map = BSGMap(
        _root="/repo",
        _by_file={"src/a.py": [_entity("a", "src/a.py", category="source")]},
    )
    baseline_path.write_text(json.dumps(baseline_map.to_dict()), encoding="utf-8")
    delta = export_mod._generate_delta_view(current, baseline_path)
    assert delta["view_type"] == "delta"
    assert "stats" in delta
    assert sorted(delta["modified"]) == sorted(delta["modified"])

    with pytest.raises(ValueError, match="Cannot access baseline"):
        export_mod._generate_delta_view(current, tmp_path / "missing.json")
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot load baseline"):
        export_mod._generate_delta_view(current, bad_json)
    not_dict = tmp_path / "list.json"
    not_dict.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a dictionary"):
        export_mod._generate_delta_view(current, not_dict)
    huge = tmp_path / "huge.json"
    with huge.open("wb") as fh:
        fh.seek(50 * 1024 * 1024 + 1)
        fh.write(b" ")
    with pytest.raises(ValueError, match="exceeds limit"):
        export_mod._generate_delta_view(current, huge)


def test_load_bsg_map_edge_cases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "batho.modules.storage.arrow_bundle.get_bundle",
        lambda _root: SimpleNamespace(
            get_latest_run_id=lambda: None,
            get_run_internal_id=lambda _id: None,
            get_file_artifacts=lambda *_a, **_k: [],
            repo_root=tmp_path,
            get_unindexed_files_with_details=lambda: [],
        ),
    )
    assert export_mod._load_bsg_map_from_bundle(tmp_path, None, tmp_path) is None
    assert export_mod._load_bsg_map_from_bundle(tmp_path, "run", tmp_path) is None

    class _Db:
        repo_root = tmp_path

        def __init__(self, artifacts, unindexed):
            self._artifacts = artifacts
            self._unindexed = unindexed

        def get_latest_run_id(self) -> str:
            return "run-1"

        def get_run_internal_id(self, run_id: str) -> int:
            return 1

        def get_file_artifacts(self, run_internal_id: int, include_storage: bool = True):
            return self._artifacts

        def get_unindexed_files_with_details(self):
            if isinstance(self._unindexed, Exception):
                raise self._unindexed
            return self._unindexed

    artifacts = [
        {
            "file_path": "main.py",
            "graph": {
                "entities": [
                    {
                        "id": "e1",
                        "name": "main",
                        "type": "FUNCTION",
                        "file": "ignored",
                        "start_line": 1,
                        "end_line": 2,
                        "line": 1,
                    }
                ],
                "relationships": [
                    {
                        "source_id": "e1",
                        "target_id": "/outside/other.py",
                        "type": "IMPORTS",
                    }
                ],
            },
        },
        {"file_path": "empty.py", "graph": "not-a-dict"},
    ]
    monkeypatch.setattr(
        "batho.modules.storage.arrow_bundle.get_bundle",
        lambda _root: _Db(artifacts, []),
    )
    loaded = export_mod._load_bsg_map_from_bundle(tmp_path, None, tmp_path)
    assert loaded is not None
    assert "main.py" in loaded.by_file
    assert loaded.dependencies == {"main.py": ["/outside/other.py"]}

    monkeypatch.setattr(
        "batho.modules.storage.arrow_bundle.get_bundle",
        lambda _root: _Db(artifacts, RuntimeError("no details")),
    )
    still = export_mod._load_bsg_map_from_bundle(tmp_path, None, tmp_path)
    assert still is not None and still.opaque_snapshots == {}


def test_run_export_error_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = export_mod.run_export(ExportOptions(root=tmp_path / "missing"))
    assert not missing.success and "does not exist" in missing.errors[0]

    file_root = tmp_path / "file.txt"
    file_root.write_text("x", encoding="utf-8")
    not_dir = export_mod.run_export(ExportOptions(root=file_root))
    assert not not_dir.success and "not a directory" in not_dir.errors[0]

    repo = tmp_path / "repo"
    repo.mkdir()
    no_bundle_pack = export_mod.run_export(ExportOptions(root=repo, pack=True))
    assert not no_bundle_pack.success and "No artifact bundle" in no_bundle_pack.errors[0]

    no_bundle_json = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not no_bundle_json.success
    assert "No artifact database" in no_bundle_json.errors[0]

    # create a fake bundle marker so later validation branches run
    (repo / ".batho" / "artifact").mkdir(parents=True)
    (repo / ".batho" / "artifact" / "meta.json").write_text("{}", encoding="utf-8")

    unknown_view = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="nope")
    )
    assert not unknown_view.success and "Unknown view" in unknown_view.errors[0]

    unknown_cat = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage", category="nope")
    )
    assert not unknown_cat.success and "Unknown category" in unknown_cat.errors[0]

    monkeypatch.setattr(
        export_mod, "_load_bsg_map_from_bundle", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("load boom"))
    )
    load_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not load_failed.success and "Failed to load" in load_failed.errors[0]

    monkeypatch.setattr(export_mod, "_load_bsg_map_from_bundle", lambda *_a, **_k: None)
    empty = export_mod.run_export(ExportOptions(root=repo, pack=False, view="storage"))
    assert not empty.success and "No BSG entries" in empty.errors[0]

    bsg = _sample_map()
    monkeypatch.setattr(export_mod, "_load_bsg_map_from_bundle", lambda *_a, **_k: bsg)
    monkeypatch.setattr(
        export_mod, "_apply_filters", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("filter boom"))
    )
    filter_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not filter_failed.success and "Filter error" in filter_failed.errors[0]

    monkeypatch.setattr(export_mod, "_apply_filters", lambda m, *_a, **_k: m)
    monkeypatch.setattr(
        export_mod, "_generate_view", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("render boom"))
    )
    render_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not render_failed.success and "Render error" in render_failed.errors[0]

    monkeypatch.setattr(
        export_mod, "_generate_view", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad view"))
    )
    value_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not value_failed.success and value_failed.errors == ["bad view"]

    monkeypatch.setattr(export_mod, "_generate_view", lambda m, *_a, **_k: m.render_storage_view())
    monkeypatch.setattr(
        export_mod, "_serialize", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("ser boom"))
    )
    ser_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not ser_failed.success and "Serialization error" in ser_failed.errors[0]

    monkeypatch.setattr(export_mod, "_serialize", lambda *_a, **_k: "{}")
    monkeypatch.setattr(
        export_mod, "_write_output", lambda *_a, **_k: (_ for _ in ()).throw(OSError("write boom"))
    )
    write_failed = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage")
    )
    assert not write_failed.success and "Write error" in write_failed.errors[0]

    # pack failure path
    from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

    monkeypatch.setattr(
        BathoBundleManager, "export_artifact", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("pack boom"))
    )
    pack_failed = export_mod.run_export(ExportOptions(root=repo, pack=True))
    assert not pack_failed.success and "Pack failed" in pack_failed.errors[0]

    # success path with monkeypatched writer
    written: list[tuple[str, Path]] = []
    monkeypatch.setattr(
        export_mod, "_write_output", lambda content, path: written.append((content, path))
    )
    out = repo / "out.json"
    ok = export_mod.run_export(
        ExportOptions(root=repo, pack=False, view="storage", output=out)
    )
    assert ok.success and ok.output_path == out
    assert ok.file_count == len(bsg.by_file)
    assert written
