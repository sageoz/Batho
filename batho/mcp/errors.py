"""Structured error handling for Batho MCP tools.

Provides classified error responses with `isError` flag, error types,
retryability hints, and actionable guidance for agents.
"""

from __future__ import annotations

import re
from typing import Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent

# Error type constants
CLIENT_ERROR = "client_error"
SERVER_ERROR = "server_error"
EXTERNAL_ERROR = "external_error"

_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):.*", re.DOTALL)
_FILE_LINE_RE = re.compile(r'File "[^"]*"(?:, line \d+)?')
_EXC_REPR_RE = re.compile(
    r"\b(?:[A-Za-z_]\w*\.)*(?:[A-Za-z_]\w*(?:Error|Exception)|Exception)\([^()\n]*\)"
)


def sanitize_error_text(text: str) -> str:
    """Strip Python stack traces and raw exception reprs from error text."""
    if not isinstance(text, str) or not text:
        return text
    cleaned = _TRACEBACK_RE.sub("", text)
    cleaned = _FILE_LINE_RE.sub("", cleaned)
    cleaned = _EXC_REPR_RE.sub("[internal error]", cleaned)
    # Collapse whitespace introduced by removed lines while keeping the text readable.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned or "An error occurred."


def sanitize_error_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_error_text(value)
    if isinstance(value, dict):
        return {k: sanitize_error_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_error_value(v) for v in value]
    return value


def err(
    msg: str,
    error_type: str = CLIENT_ERROR,
    retryable: bool = False,
    hint: str | None = None,
    details: dict[str, Any] | None = None,
) -> ToolResult:
    """Build a structured error ToolResult.

    Args:
        msg: Human-readable error message.
        error_type: One of CLIENT_ERROR, SERVER_ERROR, EXTERNAL_ERROR.
        retryable: Whether the agent should retry the call.
        hint: Actionable next step for the agent.
        details: Optional structured context for the error.
    """
    msg = sanitize_error_text(msg)
    if hint:
        hint = sanitize_error_text(hint)
    content_text = f"Error: {msg}"
    if hint:
        content_text += f"\nHint: {hint}"

    structured: dict = {
        "error": True,
        "error_type": error_type,
        "message": msg,
        "retryable": retryable,
    }
    if hint:
        structured["hint"] = hint
    if details:
        structured["details"] = sanitize_error_value(details)

    return ToolResult(
        content=[TextContent(type="text", text=content_text)],
        structured_content=structured,
        is_error=True,
    )
