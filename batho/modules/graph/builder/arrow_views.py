"""batho/modules/graph/builder/arrow_views.py — dict/list views over ArrowGraph.

Mirrors the ``dict[str, Entity]`` / ``list[Relationship]`` surfaces used by
graph consumers without materializing the full store.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterator

from batho.core.schemas import Entity, Relationship

if TYPE_CHECKING:
    from batho.modules.graph.builder.arrow_graph import ArrowGraph


class ArrowEntityView:
    """Dict-like view over an :class:`ArrowGraph`'s entities.

    Reconstructs ``Entity`` objects on read and decomposes them on write.
    Mirrors the ``dict[str, Entity]`` surface used by consumers:
    ``__getitem__`` / ``__setitem__`` / ``__contains__`` / ``__len__`` /
    ``keys`` / ``values`` / ``items`` / ``get`` / ``pop`` / iteration.
    """

    __slots__ = ("_graph",)

    def __init__(self, graph: "ArrowGraph") -> None:
        self._graph = graph

    def __getitem__(self, entity_id: str) -> Entity:
        entity = self._graph.get_entity(entity_id)
        if entity is None:
            raise KeyError(entity_id)
        return entity

    def __setitem__(self, entity_id: str, entity: Entity) -> None:
        self._graph.update_entity(entity_id, entity)

    def __contains__(self, entity_id: object) -> bool:
        return isinstance(entity_id, str) and entity_id in self._graph

    def __len__(self) -> int:
        return len(self._graph)

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def keys(self) -> list[str]:
        return self._graph.get_all_nodes()

    def values(self) -> Iterator[Entity]:
        yield from self._graph._iter_entities()

    def items(self) -> Iterator[tuple[str, Entity]]:
        graph = self._graph
        for eid, entity in zip(graph.get_all_nodes(), graph._iter_entities()):
            yield eid, entity

    def get(self, entity_id: str, default: Any = None) -> Any:
        entity = self._graph.get_entity(entity_id)
        return entity if entity is not None else default

    def pop(self, entity_id: str, *default: Any) -> Any:
        entity = self._graph.get_entity(entity_id)
        if entity is None:
            if default:
                return default[0]
            raise KeyError(entity_id)
        self._graph.remove_node(entity_id)
        return entity


class ArrowRelView:
    """List-like view over an :class:`ArrowGraph`'s relationships.

    Mirrors the ``list[Relationship]`` surface used by consumers:
    iteration, ``len()``, integer indexing, truthiness.
    """

    __slots__ = ("_graph",)

    def __init__(self, graph: "ArrowGraph") -> None:
        self._graph = graph

    def __iter__(self) -> Iterator[Relationship]:
        return self._graph._iter_relationships()

    def __len__(self) -> int:
        return self._graph._rel_count()

    def __getitem__(self, index: int) -> Relationship:
        graph = self._graph
        rels_len = len(self)
        if index < 0:
            index += rels_len
        if index < 0 or index >= rels_len:
            raise IndexError(index)
        # O(1): reconstruct the relationship at the given row index directly.
        graph._ensure_phase2()
        if graph._compacted:
            return graph._rel_at(index)
        return graph._rel_dicts[index]
