"""batho/modules/agent_layer — the surviving agent-state layer (spec-03).

``.batho/agent/`` is the canonical home for state produced by agents rather
than the engine: community refinement decisions, the refinement journal, and
repo-specific generated plugins. Unlike ``.batho/artifact/`` it is never
deleted by rebuilds — survival is a contract guarded by test, not an
accident of deletion ordering. The folder is small text by design and may
be committed to version control (the repo's .gitignore carves it out).
"""

from __future__ import annotations

from pathlib import Path

AGENT_DIRNAME = "agent"
DECISIONS_DIRNAME = "decisions"
PLUGINS_DIRNAME = "plugins"
JOURNAL_FILENAME = "journal.jsonl"
JOURNAL_SCHEMA = "batho.agent_journal.v1"

# Journal op union (val_bpb spec PL-1). Community ops are replayed by
# membership matching; ``plugin_apply`` (applier audit), ``attempt``
# (supervisor decision records), and ``apply_published`` (task-20 RB-1:
# refine_apply / plugins-apply publication records — the trial loop's
# candidate-detection baseline) are inert to replay — the replay worklist
# is built by partitioning on the community ops only, and the explicit
# filter in community_replay keeps unknown future ops provably inert.
COMMUNITY_JOURNAL_OPS = frozenset({"label", "merge", "split"})
PLUGIN_APPLY_OP = "plugin_apply"
ATTEMPT_OP = "attempt"
APPLY_PUBLISHED_OP = "apply_published"


def agent_dir(root: Path | str) -> Path:
    """The agent layer directory for a repo root — sibling of the artifact
    dir so custom ``paths.artifact_dir`` layouts stay consistent."""
    from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir

    return resolve_bundle_dir(root).parent / AGENT_DIRNAME


def decisions_dir(root: Path | str) -> Path:
    return agent_dir(root) / DECISIONS_DIRNAME


def plugins_dir(root: Path | str) -> Path:
    return agent_dir(root) / PLUGINS_DIRNAME


def journal_path(root: Path | str) -> Path:
    return agent_dir(root) / JOURNAL_FILENAME


def ensure_agent_layout(root: Path | str) -> Path:
    """Create the agent layer layout if absent; return the agent dir."""
    base = agent_dir(root)
    (base / DECISIONS_DIRNAME).mkdir(parents=True, exist_ok=True)
    (base / PLUGINS_DIRNAME).mkdir(parents=True, exist_ok=True)
    return base
