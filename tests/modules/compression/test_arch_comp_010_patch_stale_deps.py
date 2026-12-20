"""ARCH-COMP-010: BSGMap.patch removes deleted files from dependency targets."""

from __future__ import annotations

from types import SimpleNamespace

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.graph.builder.codegraph import InMemoryGraph
from batho.modules.storage.arrow_bundle.incremental import FileChangeType

_ROOT = "/repo"


def _entity(name: str, file_name: str) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file=f"{_ROOT}/{file_name}",
        start_line=1,
        end_line=3,
    )


def _graph(entities: list[Entity], relationships: list[Relationship] | None = None) -> InMemoryGraph:
    graph = InMemoryGraph()
    for entity in entities:
        graph.add_entity(entity)
    for rel in relationships or []:
        graph.add_relationship(rel)
    return graph


def test_arch_comp_010_patch_drops_deleted_target_from_unchanged_dependencies() -> None:
    a = _entity("a", "a.py")
    b = _entity("b", "b.py")
    c = _entity("c", "c.py")
    d = _entity("d", "d.py")
    rels = [
        Relationship(source_id=a.id, target_id=b.id, type=RelationshipType.IMPORTS),
        Relationship(source_id=c.id, target_id=b.id, type=RelationshipType.CALLS),
        Relationship(source_id=c.id, target_id=d.id, type=RelationshipType.USES),
    ]
    bsg = BSGMap.build(_graph([a, b, c, d], rels), root=_ROOT)
    assert bsg.dependencies["a.py"] == ["b.py"]
    assert set(bsg.dependencies["c.py"]) == {"b.py", "d.py"}

    change = SimpleNamespace(path=f"{_ROOT}/b.py", change_type=FileChangeType.DELETED)
    bsg.patch([change], _graph([a, c, d]))

    assert "b.py" not in bsg.by_file
    assert "b.py" not in bsg.dependencies.get("a.py", [])
    assert "a.py" not in bsg.dependencies
    assert bsg.dependencies["c.py"] == ["d.py"]

    files_view = bsg.render_files_json(
        repo_name="repo", timestamp="2024-01-01T00:00:00+00:00"
    )
    for category in files_view["categories"]:
        for directory in category["directories"]:
            for entry in directory["files"]:
                assert "b.py" not in entry.get("dependencies", [])

    overview = bsg.render_overview_json(
        repo_name="repo", timestamp="2024-01-01T00:00:00+00:00"
    )
    assert all(row["dependency"] != "b.py" for row in overview["top_dependencies"])


def test_arch_comp_010_patch_deleted_and_modified_same_pass() -> None:
    a = _entity("a", "a.py")
    b = _entity("b", "b.py")
    c = _entity("c", "c.py")
    rels = [
        Relationship(source_id=a.id, target_id=b.id, type=RelationshipType.IMPORTS),
        Relationship(source_id=a.id, target_id=c.id, type=RelationshipType.IMPORTS),
    ]
    bsg = BSGMap.build(_graph([a, b, c], rels), root=_ROOT)

    a2 = _entity("a2", "a.py")
    changes = [
        SimpleNamespace(path=f"{_ROOT}/a.py", change_type=FileChangeType.MODIFIED),
        SimpleNamespace(path=f"{_ROOT}/b.py", change_type=FileChangeType.DELETED),
    ]
    rel_keep = Relationship(
        source_id=a2.id, target_id=c.id, type=RelationshipType.IMPORTS
    )
    bsg.patch(changes, _graph([a2, c], [rel_keep]))

    assert bsg.dependencies["a.py"] == ["c.py"]
