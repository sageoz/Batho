"""End-to-end refinement-replay wiring test (spec-03 Phase C, F4).

Pins the build-path wiring of ``replay_from_journal``: build a fixture
repo, apply a v2 merge+label decisions file (journaling enabled), force a
full rebuild, and assert the union + label survive with zero manual
re-application. Reuses the survival-guard scaffolding pattern from
test_build.py::test_agent_layer_survives_full_rebuild.
"""

from __future__ import annotations

from pathlib import Path

from batho.orchestrator.build import BuildOptions, run_build

_FIXTURE_FILES: dict[str, str] = {
    name: "\n".join(
        f"def {prefix}_f{i}(x):\n    return {prefix}_f{i - 1}(x) if i else x\n"
        for i in range(6)
    )
    for name, prefix in (
        ("src/auth.py", "auth"),
        ("src/billing.py", "bill"),
        ("src/util.py", "util"),
    )
}


def _write_fixture(root: Path) -> None:
    for rel, content in _FIXTURE_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _community_rows(root: Path) -> list[dict]:
    from batho.mcp.community_summaries import load_communities

    return load_communities(root / ".batho" / "artifact")


def _live_leaves(rows: list[dict]) -> list[dict]:
    has_children = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    return [
        r
        for r in rows
        if r.get("community_id") not in has_children and r.get("absorbed_into") is None
    ]


def test_refinements_survive_full_rebuild_via_replay(tmp_path: Path):
    from batho.modules.agent_layer import journal_path
    from batho.modules.graph.community_decisions import (
        CommunityDecisions,
        apply_decisions,
        compute_bundle_hash,
        compute_member_digest,
    )
    from batho.modules.graph.community_replay import read_replay_report
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

    root = tmp_path / "repo"
    root.mkdir()
    _write_fixture(root)

    res = run_build(BuildOptions(root=root, force_full=True, verbose=False))
    assert res.success, f"seed build failed: {res.warnings}"

    rows = _community_rows(root)
    leaves = sorted(_live_leaves(rows), key=lambda r: r.get("community_id", 0))
    assert len(leaves) >= 2, f"fixture must yield ≥2 communities, got {len(leaves)}"
    into, member = leaves[0], leaves[1]
    into_members = sorted(str(m) for m in into.get("member_entity_ids") or [])
    member_members = sorted(str(m) for m in member.get("member_entity_ids") or [])
    union = sorted(set(into_members) | set(member_members))

    # v2 decisions: merge + label, both anchored by member digests.
    decisions = CommunityDecisions.model_validate(
        {
            "schema": "batho.community_decisions.v2",
            "labels": [
                {
                    "community_id": into["community_id"],
                    "name": "United Core",
                    "member_digest": compute_member_digest(into_members),
                }
            ],
            "merges": [
                {
                    "into": into["community_id"],
                    "members": [member["community_id"]],
                    "evidence": ["same parent directory src"],
                    "member_digests": [
                        compute_member_digest(into_members),
                        compute_member_digest(member_members),
                    ],
                }
            ],
        }
    )
    new_rows, errors, stats = apply_decisions(
        decisions,
        rows,
        None,  # affinity path needs rows only (shared parent dir)
        compute_bundle_hash(rows, None),
        min_community_entities=3,
        journal_root=root,
        source_file="decisions.json",
    )
    assert errors == []
    assert stats["applied"] == 2
    assert len(stats["journal_records"]) == 2
    # Journal-after-durable-write: apply_decisions no longer appends — the
    # journal must be absent until the caller commits the artifact, then
    # appends the returned records (mirrors `batho communities apply`).
    assert not journal_path(root).exists()

    # Mimic `batho communities apply`: the applier is the only writer.
    db = BathoBundle(root)
    db.commit_simple_table(
        "communities", new_rows, COMMUNITIES_SCHEMA, db.get_latest_run_id()
    )
    from batho.modules.agent_layer.journal import append_journal_entries

    assert append_journal_entries(root, stats["journal_records"]) == 2
    assert journal_path(root).exists()

    # Full rebuild — replay must reconstitute merge + label from the journal.
    res = run_build(BuildOptions(root=root, force_full=True, verbose=False))
    assert res.success, f"rebuild failed: {res.warnings}"

    rebuilt = _community_rows(root)
    rebuilt_leaves = _live_leaves(rebuilt)
    union_row = next(
        (
            r
            for r in rebuilt_leaves
            if sorted(str(m) for m in r.get("member_entity_ids") or []) == union
        ),
        None,
    )
    assert (
        union_row is not None
    ), "merged union missing after rebuild — replay did not reconstitute it"
    assert union_row["llm_label"] == "United Core"
    assert union_row["label_source"] == "agent:replay"
    assert union_row["entity_count"] == len(union)
    assert union_row["file_count"] == 2
    assert union_row["is_singleton"] is False
    assert union_row["label_input_hash"]

    # No nulls in any non-nullable column post-replay.
    for row in rebuilt:
        for col in (
            "community_id",
            "name",
            "entity_count",
            "file_count",
            "is_singleton",
        ):
            assert row[col] is not None, f"null in non-nullable column {col}"

    # The persisted replay report tells the agent what replayed.
    report = read_replay_report(root / ".batho" / "agent")
    assert report is not None
    assert report["replayed"] == 2
    assert report["dead"] == 0
