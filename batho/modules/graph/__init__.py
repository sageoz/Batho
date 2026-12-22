"""Graph module re-exports."""

from .builder.arrow_graph import ArrowGraph as ArrowGraph
from .builder.codegraph import CodeGraphIndexer as CodeGraphIndexer
from .builder.codegraph import IncrementalGraphUpdater as IncrementalGraphUpdater
from .builder.codegraph import InMemoryGraph as InMemoryGraph
from .builder.factory import create_graph as create_graph
from .builder.factory import resolve_graph_backend as resolve_graph_backend
from .builder.protocol import GraphBackend as GraphBackend
from .builder.updater import validate_graph_consistency as validate_graph_consistency
from .community import Community as Community
from .community import communities_to_rows as communities_to_rows
from .community import detect_communities as detect_communities
from .diff_engine.node_diff import NodeDiff as NodeDiff
from .diff_engine.node_diff import diff_file_nodes as diff_file_nodes
from .incremental import get_current_branch as get_current_branch
from .incremental import get_head_commit as get_head_commit
from .incremental import is_git_repo as is_git_repo
from .reconstructor.reconstructor import FileReconstructor as FileReconstructor

__all__ = [
    "InMemoryGraph",
    "ArrowGraph",
    "GraphBackend",
    "create_graph",
    "resolve_graph_backend",
    "IncrementalGraphUpdater",
    "validate_graph_consistency",
    "CodeGraphIndexer",
    "FileReconstructor",
    "NodeDiff",
    "diff_file_nodes",
    "is_git_repo",
    "get_head_commit",
    "get_current_branch",
    "Community",
    "detect_communities",
    "communities_to_rows",
]
