"""
batho/context/reconstructor.py — BSG Reconstruction Engine (Phase 3).

Provides lossless file reconstruction from BSG entities with integrity
checks.  Complements the gap-extraction pipeline (Phase 2): once every
byte of a source file has been captured in Entity.raw_content fields,
FileReconstructor can reassemble the original file by concatenating
raw_content in byte order.

Design principles:
- Pure in-memory operations — never touches disk.
- Deterministic: same entities always produce the same output.
- Hash verification is opt-in (controlled by config flag).
"""

from __future__ import annotations

import time
from typing import Any, Callable

from batho.utils.hash import compute_bytes_hash
from batho.utils.logging import get_logger

from batho.core.schemas import (
    Entity,
    EntityType,
    FileSnapshot,
    IntegrityError,
    ReconstructionError,
    ReconstructionResult,
)

logger = get_logger(__name__, operation="reconstructor")


# ---------------------------------------------------------------------------
# FileReconstructor
# ---------------------------------------------------------------------------


class FileReconstructor:
    """
    Reconstructs source files from BSG entities by concatenating
    ``raw_content`` in byte order.

    All methods are pure — no disk I/O, no side-effects.  Disk writes
    and CLI output are the caller's responsibility.
    """

    def __init__(self) -> None:
        self._logger = get_logger(__name__, operation="reconstructor")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def reconstruct_file(
        self,
        file_path: str,
        entities: list[Entity],
        original_hash: str | None = None,
        original_content: str | None = None,
        original_size: int | None = None,
    ) -> ReconstructionResult:
        """
        Reconstruct a file from its BSG entities.

        Args:
            file_path: Path to the file (for error reporting / result metadata).
            entities: All entities covering the file, including SYNTAX_GLUE gap
                      entities. Must have ``raw_content`` or ``raw_bytes`` set
                      and valid byte spans.
            original_hash: Optional SHA256 hex digest of the original file
                           content.  If provided and the reconstructed hash
                           does not match, raises ``IntegrityError``.
            original_content: Optional original file content (string).  If
                              provided, ``original_hash`` is derived from it
                              automatically when not explicitly given.
            original_size: Optional independent source size in bytes (e.g.
                           ``FileSnapshot.file_size``). Preferred over the
                           observed entity extent when computing coverage.

        Returns:
            A ``ReconstructionResult`` summarising the outcome.

        Raises:
            ReconstructionError: If no entity carries reconstructable bytes,
                                 the entity list is empty, or coverage is
                                 insufficient.
            IntegrityError: If ``original_hash`` is given and the
                            reconstructed hash does not match.
        """
        t0 = time.perf_counter()

        # --- Guard: non-empty entities ---
        if not entities:
            raise ReconstructionError(
                message="No entities provided for reconstruction",
                file_path=file_path,
                entity_count=0,
            )

        # --- Validate entities ---
        for ent in entities:
            try:
                byte_len = self._entity_byte_length(ent)
                if byte_len is None:
                    continue
                if (
                    ent.end_byte < ent.start_byte
                    or (ent.end_byte - ent.start_byte) != byte_len
                ):
                    self._logger.warning(
                        "entity_coverage_mismatch",
                        entity_id=ent.id,
                        start_byte=ent.start_byte,
                        end_byte=ent.end_byte,
                        raw_len=byte_len,
                    )
            except ValueError as exc:
                if ent.raw_content is not None or ent.raw_bytes is not None:
                    raise ReconstructionError(
                        message=str(exc),
                        file_path=file_path,
                        entity_count=len(entities),
                    ) from exc

        selected = self._select_covering_entities(entities)

        if not selected:
            raise ReconstructionError(
                message="No covering entities after overlap resolution",
                file_path=file_path,
                entity_count=len(entities),
            )

        # --- Concatenate raw_content, preferring raw_bytes for lossless reconstruction ---
        # Also accumulate entity_bytes in this single loop to avoid a second pass
        # (RECON-02: eliminates the separate entity_bytes summation below).
        reconstructed_parts: list[bytes] = []
        entity_bytes: int = 0
        for e in selected:
            if e.raw_bytes is not None:
                # Use raw_bytes for lossless reconstruction
                reconstructed_parts.append(e.raw_bytes)
                entity_bytes += len(e.raw_bytes)
            elif e.raw_content is not None:
                # Fallback to decoded content
                chunk = e.raw_content.encode("utf-8")
                reconstructed_parts.append(chunk)
                entity_bytes += len(chunk)
            else:
                raise ReconstructionError(
                    message=f"Entity '{e.id}' has neither raw_bytes nor raw_content",
                    file_path=file_path,
                    entity_count=len(entities),
                )

        reconstructed_bytes = b"".join(reconstructed_parts)
        reconstructed = reconstructed_bytes.decode("utf-8", errors="replace")
        raw_reconstructed_hash = compute_bytes_hash(reconstructed_bytes)
        decoded_reencoded_hash = compute_bytes_hash(reconstructed.encode("utf-8"))

        # --- Compute byte coverage ---
        # Independent source size: original content bytes > explicit
        # original_size/snapshot file_size. Without either, the observed
        # entity extent is only an upper bound — completeness cannot be
        # certified (unless a matching hash verifies the bytes).
        if original_content is not None:
            independent_total: int | None = len(original_content.encode("utf-8"))
        elif original_size is not None and original_size >= 0:
            independent_total = int(original_size)
        else:
            independent_total = None
        observed_extent = max(
            (
                e.end_byte
                for e in entities
                if self._entity_byte_length(e) is not None
            ),
            default=0,
        )
        total_bytes = (
            independent_total
            if independent_total is not None
            else observed_extent
        )

        # --- Resolve original hash ---
        resolved_original_hash: str = original_hash or ""
        if original_content is not None and not original_hash:
            resolved_original_hash = compute_bytes_hash(
                original_content.encode("utf-8")
            )

        # --- Integrity check ---
        hash_match = False
        reconstructed_hash = decoded_reencoded_hash
        if resolved_original_hash:
            if resolved_original_hash == raw_reconstructed_hash:
                hash_match = True
                reconstructed_hash = raw_reconstructed_hash
            elif resolved_original_hash == decoded_reencoded_hash:
                hash_match = True
                reconstructed_hash = decoded_reencoded_hash

        # Interval accounting over selected spans (non-overlapping forward
        # chain). Gaps are measured from byte 0 to total_bytes, so leading,
        # internal, and trailing missing ranges are all explicit.
        merged_spans: list[tuple[int, int]] = []
        for e in sorted(selected, key=lambda x: (x.start_byte, x.end_byte)):
            if merged_spans and e.start_byte <= merged_spans[-1][1]:
                merged_spans[-1] = (
                    merged_spans[-1][0],
                    max(merged_spans[-1][1], e.end_byte),
                )
            else:
                merged_spans.append((e.start_byte, e.end_byte))
        covered_bytes = sum(end - start for start, end in merged_spans)
        gap_ranges: list[tuple[int, int]] = []
        if merged_spans:
            if merged_spans[0][0] > 0:
                gap_ranges.append((0, merged_spans[0][0]))
            for (_, prev_end), (next_start, _) in zip(
                merged_spans, merged_spans[1:]
            ):
                if next_start > prev_end:
                    gap_ranges.append((prev_end, next_start))
            if merged_spans[-1][1] < total_bytes:
                gap_ranges.append((merged_spans[-1][1], total_bytes))
        elif total_bytes > 0:
            gap_ranges.append((0, total_bytes))

        if hash_match:
            byte_coverage = 1.0
            coverage_ok = True
            coverage_status = "exact"
            # Hash verification proves the reconstructed bytes; interval
            # gaps are irrelevant to the verified result.
            gap_ranges = []
        else:
            byte_coverage = (
                min(1.0, covered_bytes / total_bytes)
                if total_bytes > 0
                else (1.0 if not gap_ranges else 0.0)
            )
            if independent_total is not None:
                coverage_ok = (
                    not gap_ranges and covered_bytes >= independent_total
                )
                coverage_status = "exact" if coverage_ok else "gapped"
            else:
                coverage_ok = False
                coverage_status = "gapped" if gap_ranges else "unknown-total"

        if not coverage_ok:
            if gap_ranges:
                self._logger.warning(
                    "reconstruction_coverage_gap",
                    file_path=file_path,
                    total_bytes=total_bytes,
                    entity_bytes=entity_bytes,
                )
            elif not hash_match and independent_total is None:
                self._logger.warning(
                    "reconstruction_coverage_unknown_total",
                    file_path=file_path,
                    observed_extent=observed_extent,
                    entity_bytes=entity_bytes,
                )
        # Raise on hash mismatch when any reference is available
        if resolved_original_hash and not hash_match:
            raise IntegrityError(
                message=(
                    f"Hash mismatch for {file_path}: "
                    f"expected {resolved_original_hash}, got {reconstructed_hash}"
                ),
                file_path=file_path,
                expected_hash=resolved_original_hash,
                actual_hash=reconstructed_hash,
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000)

        warnings: list[str] = []
        if gap_ranges:
            warnings.append(
                "Entity byte ranges do not form a contiguous span; "
                "gaps detected in reconstruction"
            )
        if byte_coverage < 1.0:
            warnings.append(
                f"Byte coverage is {byte_coverage:.2%}; "
                f"reconstructed content may be incomplete"
            )
        if not hash_match and independent_total is None:
            warnings.append(
                "Total source size is unavailable; byte coverage is an upper "
                f"bound over the observed extent ({observed_extent} bytes) — "
                "completeness cannot be certified without original content, "
                "source size, or a matching hash"
            )

        return ReconstructionResult(
            success=True,
            file_path=file_path,
            reconstructed_content=reconstructed,
            original_hash=resolved_original_hash,
            reconstructed_hash=reconstructed_hash,
            hash_match=hash_match,
            entity_count=len(entities),
            gap_count=sum(
                1
                for e in selected
                if e.type == EntityType.SYNTAX_GLUE
            ),
            byte_coverage=round(byte_coverage, 4),
            reconstruction_time_ms=elapsed_ms,
            errors=[],
            warnings=warnings,
            coverage_status=coverage_status,
        )


    def reconstruct_from_snapshot(
        self,
        snapshot: FileSnapshot,
        entity_lookup: Callable[[str], Entity | None] | dict[str, Entity],
    ) -> ReconstructionResult:
        """
        Reconstruct a file from a ``FileSnapshot``.

        Resolves ``snapshot.entity_ids`` to ``Entity`` objects using
        the provided lookup, then delegates to ``reconstruct_file``.

        Args:
            snapshot: A ``FileSnapshot`` with ``entity_ids`` populated.
            entity_lookup: Either a callable ``(entity_id: str) -> Entity | None``
                           or a dict ``{entity_id: Entity}``.

        Returns:
            A ``ReconstructionResult``.

        Raises:
            ReconstructionError: If entities cannot be resolved.
            IntegrityError: If hash verification fails.
        """
        # Normalise lookup to a callable
        if isinstance(entity_lookup, dict):
            lookup_fn: Callable[[str], Entity | None] = entity_lookup.get  # type: ignore[assignment]
        else:
            lookup_fn = entity_lookup

        resolved: list[Entity] = []
        missing_ids: list[str] = []

        for eid in snapshot.entity_ids:
            entity = lookup_fn(eid)
            if entity is None:
                missing_ids.append(eid)
            else:
                resolved.append(entity)

        if missing_ids:
            self._logger.warning(
                "snapshot_missing_entities",
                file_path=snapshot.file_path,
                missing_count=len(missing_ids),
                missing_ids=missing_ids,
            )

        if not resolved:
            raise ReconstructionError(
                message=(
                    f"No entities could be resolved from snapshot "
                    f"for {snapshot.file_path}"
                ),
                file_path=snapshot.file_path,
                entity_count=0,
            )

        # Build original_hash from snapshot metadata; file_size is the
        # independent source extent for honest coverage when no hash exists.
        original_hash = snapshot.file_hash or None
        original_size = snapshot.file_size if snapshot.file_size > 0 else None

        return self.reconstruct_file(
            file_path=snapshot.file_path,
            entities=resolved,
            original_hash=original_hash,
            original_size=original_size,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _entity_byte_length(entity: Entity) -> int | None:
        """Byte length of an entity's reconstructable payload, or None.

        ``raw_bytes`` wins when present (lossless for invalid UTF-8);
        ``raw_content`` is the UTF-8 fallback. Entities carrying neither are
        not reconstructable evidence and are skipped by selection.
        """
        if entity.raw_bytes is not None:
            return len(entity.raw_bytes)
        if entity.raw_content is not None:
            return len(entity.raw_content.encode("utf-8"))
        return None

    @staticmethod
    def _select_covering_entities(entities: list[Entity]) -> list[Entity]:
        """Select a forward, non-overlapping chain of payload-bearing entities.

        Sort by start_byte (asc), end_byte (desc), id so outer/parent spans
        come before nested duplicates. Keep entities that start at or after
        the current cursor — forward-disjoint spans are retained so gaps
        stay visible — and skip nested/overlapping duplicates. Entities
        without raw_bytes/raw_content are skipped.
        """
        eligible = [
            e for e in entities
            if (e.raw_bytes is not None or e.raw_content is not None)
            and e.end_byte > e.start_byte
        ]
        sorted_ents = sorted(
            eligible,
            key=lambda e: (e.start_byte, -e.end_byte, e.id),
        )
        if not sorted_ents:
            return []

        selected: list[Entity] = []
        cursor: int | None = None
        for ent in sorted_ents:
            if cursor is not None and ent.start_byte < cursor:
                continue
            selected.append(ent)
            cursor = ent.end_byte
        return selected

    @staticmethod
    def _check_coverage(entities: list[Entity], file_size: int) -> bool:
        """Return True if entity byte ranges span the entire file size."""
        if not entities:
            return file_size == 0
        sorted_ents = sorted(entities, key=lambda e: (e.start_byte, e.end_byte))
        cursor = 0
        for ent in sorted_ents:
            if ent.start_byte > cursor:
                return False
            cursor = max(cursor, ent.end_byte)
        return cursor >= file_size