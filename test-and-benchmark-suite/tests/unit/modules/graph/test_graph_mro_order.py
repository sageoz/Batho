"""ARCH-GRAPH-004: Python MRO member lookup preserves declared base order."""

from __future__ import annotations

from pathlib import Path

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.codegraph import CodeGraphIndexer, InMemoryGraph

_PKG = "batho test pkg 1.0.0"


def _cls(name: str, file: str, eid: str, *, bases: list[str] | None = None) -> Entity:
    meta = {"bases": bases} if bases is not None else {}
    return Entity(
        type=EntityType.CLASS,
        name=name,
        file=file,
        start_line=1,
        end_line=5,
        metadata=meta,
        id_override=eid,
    )


def _method(name: str, file: str, eid: str, parent_id: str) -> Entity:
    return Entity(
        type=EntityType.METHOD,
        name=name,
        file=file,
        start_line=2,
        end_line=3,
        parent_id=parent_id,
        id_override=eid,
    )


def test_declared_base_order_beats_entity_id_order(tmp_path: Path) -> None:
    root = tmp_path
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(root))
    graph = InMemoryGraph()
    sm = ScopeManager()

    # Entity ids deliberately sort B before A; declared bases are [A, B].
    a_id = f"{_PKG} z_a.py/A#"
    b_id = f"{_PKG} a_b.py/B#"
    a = _cls("A", str(root / "z_a.py"), a_id)
    b = _cls("B", str(root / "a_b.py"), b_id)
    a_foo = _method("A.foo", str(root / "z_a.py"), f"{_PKG} z_a.py/A#foo#", a_id)
    b_foo = _method("B.foo", str(root / "a_b.py"), f"{_PKG} a_b.py/B#foo#", b_id)
    child = _cls(
        "C",
        str(root / "c.py"),
        f"{_PKG} c.py/C#",
        bases=["A", "B"],
    )
    child_run = _method("C.run", str(root / "c.py"), f"{_PKG} c.py/C#run#", child.id)
    for ent in (a, b, a_foo, b_foo, child, child_run):
        graph.add_entity(ent)
    for name, ent in (("A", a), ("B", b), ("C", child)):
        sm.define_symbol(name, ent.id, "CLASS", is_global=True)

    stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="self.foo",
        file=str(root / "c.py"),
        start_line=4,
        end_line=4,
        metadata={
            "reference_type": "calls",
            "resolution_reason": "contextual_stub",
            "stub_resolution_state": "pending",
            "caller_scope": child_run.id,
            "target_name": "self.foo",
            "receiver_var": "self",
        },
        id_override=f"unresolved:{child_run.id}@4::self.foo",
    )
    graph.add_entity(stub)

    indexer.resolve_contextual_stubs(graph, sm)
    updated = graph.get_entity(stub.id)
    assert updated is not None
    assert updated.metadata["resolved_target_id"] == a_foo.id
    assert updated.metadata["resolution_strategy"] == "enclosing_class_method"
    indexer.close()


def test_enclosing_class_fallback_refuses_ambiguous_directory_match(
    tmp_path: Path,
) -> None:
    root = tmp_path
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c"), root=str(root))
    graph = InMemoryGraph()
    for name in ("a", "b"):
        graph.add_entity(
            _cls(
                "Thing",
                str(root / "pkg" / f"{name}.py"),
                f"{_PKG} pkg/{name}/Thing#",
            )
        )
    stub = Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name="self.foo",
        file=str(root / "pkg" / "a.py"),
        start_line=1,
        end_line=1,
        metadata={
            "caller_scope": f"{_PKG} pkg/Thing#run_[abcd]().@3",
            "target_name": "self.foo",
            "receiver_var": "self",
            "resolution_reason": "contextual_stub",
            "reference_type": "calls",
        },
    )
    assert indexer._enclosing_class_entity(stub, graph) is None
    indexer.close()
