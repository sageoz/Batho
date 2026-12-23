"""batho/mcp/timestamps.py — tolerant ISO-8601 epoch parsing for MCP ordering."""

from __future__ import annotations

from datetime import datetime, timezone


def parse_timestamp_epoch(value: str | None) -> float:
    """Parse an ISO-8601 timestamp to epoch seconds; invalid sorts oldest."""
    if not value:
        return 0.0
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()
