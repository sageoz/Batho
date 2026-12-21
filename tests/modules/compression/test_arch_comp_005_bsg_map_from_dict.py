"""ARCH-COMP-005: from_dict rejects reserved list-valued payload keys."""

from __future__ import annotations

import pytest

from batho.modules.compression.bsg_map import BSGMap


def test_arch_comp_005_reserved_list_keys_are_not_fabricated_as_files() -> None:
    payload = {
        "schema_version": "bsg.v1",
        "root": "/repo",
        "entities": [
            {
                "type": "function",
                "name": "fn",
                "file": "src/a.py",
                "start_line": 1,
                "end_line": 2,
            }
        ],
        "relationships": [
            {"source_id": "a", "target_id": "b", "type": "CALLS"}
        ],
        "opaque_files": [
            {
                "file_path": "/repo/x.bin",
                "file_hash": "h",
                "file_size": 1,
                "encoding": "utf-8",
            }
        ],
    }

    bsg = BSGMap.from_dict(payload)

    assert sorted(bsg.by_file.keys()) == ["src/a.py"]
    assert [e.name for e in bsg.by_file["src/a.py"]] == ["fn"]
    assert "relationships" not in bsg.by_file
    assert "opaque_files" not in bsg.by_file
    assert "entities" not in bsg.by_file


def test_arch_comp_005_to_dict_round_trips_without_phantom_entities() -> None:
    payload = {
        "root": "/repo",
        "entities": [
            {
                "type": "function",
                "name": "fn",
                "file": "src/a.py",
                "start_line": 1,
                "end_line": 2,
            }
        ],
    }
    bsg = BSGMap.from_dict(payload)
    round_tripped = BSGMap.from_dict(bsg.to_dict())

    assert sorted(round_tripped.by_file.keys()) == ["src/a.py"]
    assert [e.name for e in round_tripped.by_file["src/a.py"]] == ["fn"]


def test_arch_comp_005_genuine_legacy_file_map_still_supported() -> None:
    payload = {
        "root": "/repo",
        "src/legacy.py": [
            {"name": "legacy_sym", "start_line": 3, "end_line": 4},
            {"name": 123, "start_line": 5, "end_line": 6},
            {"name": "bad_meta", "start_line": 7, "end_line": 8, "metadata": []},
        ],
    }

    bsg = BSGMap.from_dict(payload)

    assert sorted(bsg.by_file.keys()) == ["src/legacy.py"]
    assert [e.name for e in bsg.by_file["src/legacy.py"]] == ["legacy_sym"]
    assert bsg.by_file["src/legacy.py"][0].type.name == "VARIABLE"


def test_arch_comp_005_non_string_root_rejected() -> None:
    with pytest.raises(TypeError, match="root must be a string"):
        BSGMap.from_dict({"root": 42, "nodes": []})
