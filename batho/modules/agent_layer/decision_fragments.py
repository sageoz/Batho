"""batho/modules/agent_layer/decision_fragments — partial decisions documents merged at apply time.

task-25 (docs-local/tasks/task-25-mcp-decision-fragments.md) F1/F2: an agent
authors adjudication batches as SMALL WRITTEN FILES under
``.batho/agent/decisions/fragments/`` instead of assembling one giant
``decisions.json`` in memory. At apply time the shared core
(``batho.cli.communities.run_communities_apply`` — the CLI and the MCP
``refine_apply`` communities stage both call it) merges canonical +
fragments and validates the MERGED document with the existing
``batho.community_decisions`` schema, so fragments introduce zero new
schema to learn.

Design notes (task-25 F2):

- Fail-closed: duplicate entry identity across ANY sources aborts the apply
  with an error naming every declaring source — there is no last-wins
  merge. Entry identity is ``(kind, community_id)`` for merges/splits and
  ``(kind, community_id, name)`` for labels, matching the validator's
  per-entry shapes (``MergeDecision.into`` is the merge's community id).
  Duplicates within a single source are conflicts too.
- Deterministic: fragments are absorbed in sorted-filename order, sections
  in labels/merges/splits order, entries in list order; conflict records
  are sorted. Same inputs ⇒ byte-identical merged document.
- Attribution: every per-entry validation failure names the source file and
  the fragment-local entry index (task-17's lesson applied from day one);
  per-entry apply outcomes carry the originating source file.
- Archive, never delete: a successful live apply moves the consumed
  fragments to ``fragments/applied/<utc-ts>/`` so re-applies are idempotent
  and the fragment dir stays clean for the next batch.
  ``collect_fragments`` never descends into ``applied/`` — archived
  fragments are never re-read.

The canonical document is always sourced as ``decisions.json`` (its logical
name per task-25 F2); fragments as ``fragments/<file>.json``. Fragment
documents use the same labels/merges/splits sections as the canonical file;
the flat ``entries`` list from the task-25 F1 example is also accepted
(entry kind is inferred from the three schemas' disjoint required fields).
A fragment-only apply (no canonical document) defaults to schema
``batho.community_decisions.v2`` — the v2-preferred schema whose per-entry
``member_digest`` anchors make the global hash optional.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from batho.modules.agent_layer import decisions_dir
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="agent_layer")

FRAGMENTS_DIRNAME = "fragments"
APPLIED_DIRNAME = "applied"

# task-25 F2: the canonical document is sourced under its logical name;
# fragments under "fragments/<file>.json".
CANONICAL_SOURCE = "decisions.json"

# A fragment-only apply (no canonical document) defaults to the
# v2-preferred schema — per-entry member_digest anchors make the global
# hash optional there, while v1 keeps the file-fatal hash gate.
DEFAULT_FRAGMENT_SCHEMA = "batho.community_decisions.v2"

VALID_DECISION_SCHEMAS = frozenset({
    "batho.community_decisions.v1",
    "batho.community_decisions.v2",
})

# Section → per-entry kind (singular), matching the outcome "kind" values
# emitted by the decisions classifier. Iteration order is the merged
# document's section order.
SECTION_KINDS: dict[str, str] = {
    "labels": "label",
    "merges": "merge",
    "splits": "split",
}


class FragmentError(ValueError):
    """A document violates the fragment merge contract (task-25 F1/F2).

    Raised with fail-closed attribution: the message names the source file
    and, for entries, the fragment-local entry index. The apply caller
    surfaces it as ``invalid_decisions``.
    """


def fragments_dir(root: Path | str) -> Path:
    """The fragment directory for a repo root:
    ``.batho/agent/decisions/fragments``."""
    return decisions_dir(root) / FRAGMENTS_DIRNAME


def collect_fragments(root: Path | str) -> list[Path]:
    """Pending fragment files, sorted by filename.

    Only ``*.json`` directly in the fragments directory — ``applied/``
    archives are never re-read (idempotency, task-25 F2.6).
    """
    directory = fragments_dir(root)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.json"), key=lambda path: path.name)


def archive_fragments(root: Path | str) -> Path | None:
    """Move the pending fragments to ``fragments/applied/<utc-ts>/``.

    task-25 F2.6: archived, never deleted — a re-apply is idempotent
    (``collect_fragments`` never reads ``applied/``) and the fragment dir
    stays clean for the next batch. Returns the archive directory, or None
    when there is nothing to archive (no directory is created).
    """
    directory = fragments_dir(root)
    if not directory.is_dir():
        return None
    pending = sorted(directory.glob("*.json"), key=lambda path: path.name)
    if not pending:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    target = directory / APPLIED_DIRNAME / stamp
    target.mkdir(parents=True, exist_ok=True)
    for path in pending:
        shutil.move(str(path), str(target / path.name))
    LOGGER.info("fragments_archived", count=len(pending), archive_dir=str(target))
    return target


def merge_decisions(
    canonical_doc: dict[str, Any] | None,
    fragment_docs: list[tuple[str, dict[str, Any]]],
) -> tuple[dict[str, Any], dict[tuple[str, int], str], list[dict[str, Any]]]:
    """Merge the canonical decisions document with fragment documents.

    Returns ``(merged_doc, entry_sources, conflicts)``:

    - ``merged_doc`` — canonical entries first, then fragment entries in
      sorted-filename order, per section. Metadata: the canonical
      document's ``schema``/``based_on_label_input_hash`` win when present;
      a fragment-only merge takes the first declared schema (sorted order,
      default ``batho.community_decisions.v2``) and the first declared
      hash.
    - ``entry_sources`` — ``(kind, merged_index) → source`` for every
      merged entry; ``kind`` is the singular outcome kind
      (``label``/``merge``/``split``) so the applier's per-entry outcomes
      can be annotated with the originating file.
    - ``conflicts`` — sorted ``{"identity", "sources"}`` records for every
      entry identity declared more than once across ALL sources
      (duplicates within one source included). Callers must abort the
      apply — fail-closed, no last-wins.

    Raises ``FragmentError`` on contract violations (non-object documents,
    unsupported schema declarations, entries failing the decisions
    schema); messages name the fragment file and the fragment-local entry
    index. Source names are used verbatim as attribution labels.
    """
    merged: dict[str, Any] = {"labels": [], "merges": [], "splits": []}
    entry_sources: dict[tuple[str, int], str] = {}
    declarations: dict[str, list[str]] = {}
    declared_schemas: list[Any] = []
    declared_hashes: list[str] = []

    if canonical_doc is not None:
        if not isinstance(canonical_doc, dict):
            raise FragmentError(
                "canonical decisions document must be a JSON object"
            )
        _absorb_document(
            canonical_doc,
            CANONICAL_SOURCE,
            "canonical decisions document",
            merged,
            entry_sources,
            declarations,
            allow_flat=False,
        )
        # Canonical metadata wins; fragment declarations are ignored.
        if "schema" in canonical_doc:
            merged["schema"] = canonical_doc["schema"]
        if "based_on_label_input_hash" in canonical_doc:
            merged["based_on_label_input_hash"] = canonical_doc[
                "based_on_label_input_hash"
            ]

    for name, fdoc in sorted(fragment_docs, key=lambda pair: pair[0]):
        if not isinstance(fdoc, dict):
            raise FragmentError(f"{name}: fragment document must be a JSON object")
        _absorb_document(
            fdoc,
            name,
            name,
            merged,
            entry_sources,
            declarations,
            allow_flat=True,
        )
        schema = fdoc.get("schema_version")
        if schema is None:
            schema = fdoc.get("schema")
        if schema is not None:
            if schema not in VALID_DECISION_SCHEMAS:
                raise FragmentError(f"{name}: unsupported schema {schema!r}")
            declared_schemas.append(schema)
        declared_hash = fdoc.get("based_on_label_input_hash")
        if declared_hash is not None:
            if not isinstance(declared_hash, str) or not (
                8 <= len(declared_hash) <= 64
            ):
                raise FragmentError(
                    f"{name}: invalid based_on_label_input_hash "
                    "(must be an 8-64 character string)"
                )
            declared_hashes.append(declared_hash)

    if canonical_doc is None:
        merged["schema"] = (
            declared_schemas[0] if declared_schemas else DEFAULT_FRAGMENT_SCHEMA
        )
        if declared_hashes:
            merged["based_on_label_input_hash"] = declared_hashes[0]

    conflicts = [
        {"identity": identity, "sources": sorted(sources)}
        for identity, sources in sorted(declarations.items())
        if len(sources) > 1
    ]
    return merged, entry_sources, conflicts


def community_digest_map(
    community_rows: list[dict[str, Any]],
) -> dict[int, str]:
    """Map each current community id to its member digest anchor."""
    from batho.modules.graph.community_decisions import compute_member_digest

    digests: dict[int, str] = {}
    for row in community_rows:
        community_id = row.get("community_id")
        if community_id is None:
            continue
        digests[int(community_id)] = compute_member_digest(
            row.get("member_entity_ids") or []
        )
    return digests


def merge_and_validate_documents(
    canonical_doc: dict[str, Any] | None,
    fragment_docs: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Pure canonical + fragment merge and schema validation.

    Reuses ``merge_decisions`` without collecting or archiving fragments and
    without any filesystem writes. Returns
    ``{valid, merged_doc, entry_sources, conflicts, errors, warnings}``;
    duplicate identities fail closed with one error per conflict.
    """
    from pydantic import ValidationError

    from batho.modules.graph.community_decisions import CommunityDecisions

    result: dict[str, Any] = {
        "valid": False,
        "merged_doc": None,
        "entry_sources": {},
        "conflicts": [],
        "errors": [],
        "warnings": [],
    }
    try:
        merged_doc, entry_sources, conflicts = merge_decisions(
            canonical_doc, fragment_docs
        )
    except FragmentError as exc:
        result["errors"] = [str(exc)]
        return result

    result["merged_doc"] = merged_doc
    result["entry_sources"] = entry_sources
    result["conflicts"] = conflicts
    if conflicts:
        result["errors"] = [
            f"duplicate decision entry {c['identity']} declared in: "
            f"{', '.join(c['sources'])}"
            for c in conflicts
        ]
        return result

    try:
        CommunityDecisions.model_validate(merged_doc)
    except (ValidationError, ValueError, TypeError) as exc:
        result["errors"] = [f"invalid decisions schema: {exc}"]
        return result

    result["valid"] = True
    return result


# ----------------------------------------------------------------------
# Merge internals
# ----------------------------------------------------------------------


def _absorb_document(
    doc: dict[str, Any],
    source: str,
    error_prefix: str,
    merged: dict[str, Any],
    entry_sources: dict[tuple[str, int], str],
    declarations: dict[str, list[str]],
    *,
    allow_flat: bool,
) -> None:
    """Append one document's entries to the merged sections in order.

    Records each entry's ``(kind, merged_index) → source`` and declares its
    identity for duplicate detection. Raises ``FragmentError`` (attributed
    via ``error_prefix``) on shape violations; every entry must satisfy its
    decisions-schema model before it enters the merged document, so the
    caller's merged-document validation only ever attributes top-level
    failures.
    """
    from pydantic import ValidationError

    from batho.modules.graph.community_decisions import (
        LabelDecision,
        MergeDecision,
        SplitDecision,
    )

    models: dict[str, Any] = {
        "label": LabelDecision,
        "merge": MergeDecision,
        "split": SplitDecision,
    }

    # (error location, section, entry) triples in deterministic order.
    triples: list[tuple[str, str, dict[str, Any]]] = []
    if allow_flat and "entries" in doc:
        if any(section in doc for section in SECTION_KINDS):
            raise FragmentError(
                f"{error_prefix}: cannot combine flat 'entries' with "
                "labels/merges/splits section keys"
            )
        flat = doc["entries"]
        if not isinstance(flat, list):
            raise FragmentError(f"{error_prefix}: 'entries' must be a list")
        for i, entry in enumerate(flat):
            section = _infer_flat_section(error_prefix, i, entry)
            triples.append((f"entries[{i}]", section, entry))
    else:
        # The canonical schema has no "entries" key — there it is an
        # unknown extra key (ignored), never a flat entry list.
        for section in SECTION_KINDS:
            if section not in doc:
                continue
            raw = doc[section]
            if not isinstance(raw, list):
                raise FragmentError(f"{error_prefix}: {section!r} must be a list")
            for i, entry in enumerate(raw):
                triples.append((f"{section}[{i}]", section, entry))

    for loc, section, entry in triples:
        kind = SECTION_KINDS[section]
        if not isinstance(entry, dict):
            raise FragmentError(f"{error_prefix}: {loc} must be a JSON object")
        try:
            models[kind].model_validate(entry)
        except ValidationError as exc:
            raise FragmentError(
                f"{error_prefix}: {loc}: {_validation_summary(exc)}"
            ) from exc
        index = len(merged[section])
        merged[section].append(entry)
        entry_sources[(kind, index)] = source
        declarations.setdefault(_entry_identity(kind, entry), []).append(source)


def _infer_flat_section(
    error_prefix: str, index: int, entry: dict[str, Any]
) -> str:
    """Section for a flat ``entries`` item — the three decision schemas
    have disjoint required fields (``into`` for merges, ``sub_groups`` for
    splits, ``name`` for labels), so inference is deterministic for every
    well-formed entry; anything else fails closed with attribution."""
    if not isinstance(entry, dict):
        raise FragmentError(
            f"{error_prefix}: entries[{index}] must be a JSON object"
        )
    if "into" in entry:
        return "merges"
    if "sub_groups" in entry:
        return "splits"
    if "name" in entry:
        return "labels"
    raise FragmentError(
        f"{error_prefix}: entries[{index}]: cannot determine entry kind — "
        "expected label (name), merge (into+members) or split (sub_groups) "
        "fields"
    )


def _entry_identity(kind: str, entry: dict[str, Any]) -> str:
    """Entry identity per task-25 F2.4, as a readable string.

    ``(kind, community_id)`` for merges/splits and
    ``(kind, community_id, name)`` for labels. Rendered as a string so
    malformed entries (any JSON value in an id field) stay hashable and
    the string doubles as the conflict-report identity.
    """
    if kind == "label":
        return (
            f"label(community_id={entry.get('community_id')!r}, "
            f"name={entry.get('name')!r})"
        )
    if kind == "merge":
        return f"merge(into={entry.get('into')!r})"
    return f"split(community_id={entry.get('community_id')!r})"


def _validation_summary(exc: Any) -> str:
    """First pydantic error as ``loc: msg`` — the full error set stays
    chained on the FragmentError for logs."""
    errors = exc.errors()
    if not errors:
        return str(exc)
    first = errors[0]
    loc = ".".join(str(part) for part in first.get("loc") or ())
    msg = str(first.get("msg", "invalid entry"))
    return f"{loc}: {msg}" if loc else msg
