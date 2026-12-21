"""
batho/context/bsg_map/render_agent.py — Agent (LLM View) rendering.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import BSGMap


def _text_tokens(text: str) -> int:
    """Estimate token count using 4-chars-per-token heuristic.

    Uses character length instead of byte encoding for speed; the difference
    is negligible for typical symbol names and file paths (mostly ASCII).
    """
    return max(1, len(text) >> 2)


def _entity_entry(entity: Any) -> str:
    entry = f"  {entity.name} ({entity.type})"
    signature = getattr(entity, "signature", None)
    if signature:
        compact = " ".join(str(signature).split())
        if compact:
            entry = f"{entry} {compact}"
    return entry


def render_compressed(
    bsg: BSGMap, budget: int, fail_on_overflow: bool = True
) -> tuple[str, dict[str, int]]:
    """
    Render a token-budget-capped summary for LLM injection.

    ``tokens_used`` prices the exact emitted text (file headers and entries,
    including signatures). Truncation is split honestly: a file whose header
    rendered but whose entries did not all fit is *partially rendered*; files
    after it are *omitted*.
    """
    lines: list[str] = []
    tokens_used = 0
    files_partially_rendered = 0
    files_omitted = 0

    file_items = sorted(bsg._by_file.items(), key=lambda item: item[0])
    n_files = len(file_items)
    for idx, (file_path, entities) in enumerate(file_items):
        file_header = f"{file_path}:"
        header_cost = _text_tokens(file_header)
        if tokens_used + header_cost > budget:
            files_omitted += n_files - idx
            if fail_on_overflow:
                raise ValueError(
                    f"Token budget exceeded (budget={budget}, used={tokens_used}, "
                    f"next_cost={header_cost}); files_partially_rendered="
                    f"{files_partially_rendered}, files_omitted={files_omitted}"
                )
            break

        lines.append(file_header)
        tokens_used += header_cost

        ordered_entities = sorted(
            entities, key=lambda entity: (entity.start_line, entity.id)
        )
        file_truncated = False
        for entity in ordered_entities:
            entry = _entity_entry(entity)
            cost = _text_tokens(entry)
            if tokens_used + cost > budget:
                files_partially_rendered += 1
                files_omitted += n_files - idx - 1
                file_truncated = True
                if fail_on_overflow:
                    raise ValueError(
                        f"Token budget exceeded (budget={budget}, "
                        f"used={tokens_used}, next_cost={cost}); "
                        f"files_partially_rendered={files_partially_rendered}, "
                        f"files_omitted={files_omitted}"
                    )
                break
            lines.append(entry)
            tokens_used += cost
        if file_truncated:
            break

    if files_partially_rendered or files_omitted:
        lines.append(
            f"  [...truncated: {files_partially_rendered} partially rendered, "
            f"{files_omitted} files omitted]"
        )

    stats = {
        "tokens_used": tokens_used,
        "budget": budget,
        "files_partially_rendered": files_partially_rendered,
        "files_omitted": files_omitted,
    }
    return "\n".join(lines), stats
