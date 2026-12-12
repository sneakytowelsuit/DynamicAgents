"""Gateway problems (RFC 9457) and their model-facing text."""

from __future__ import annotations

from typing import Any

from hollow.core import problems as P
from hollow.core.types import Problem

PROBLEM_TOOL_NOT_PERMITTED = P.PROBLEM_TOOL_NOT_PERMITTED
PROBLEM_SESSION_NOT_ACTIVE = "session-not-active"
PROBLEM_DOWNSTREAM_ERROR = "downstream-error"
PROBLEM_UNKNOWN_TOOL = "unknown-tool"
PROBLEM_SKILL_NOT_LOADED = P.PROBLEM_SKILL_NOT_LOADED
PROBLEM_SESSION_UNKNOWN = "session-unknown"
PROBLEM_SESSION_OWNER = "session-owner-mismatch"

_TITLES = {
    PROBLEM_SESSION_NOT_ACTIVE: ("Session not active", 409),
    PROBLEM_DOWNSTREAM_ERROR: ("Downstream server error", 502),
    PROBLEM_UNKNOWN_TOOL: ("Unknown tool", 404),
    PROBLEM_SESSION_UNKNOWN: ("Session not found", 404),
    PROBLEM_SESSION_OWNER: ("Session not found", 404),
}


def problem(slug: str, detail: str, *, base_uri: str, **ext: Any) -> Problem:
    title, status = _TITLES.get(slug, (None, None))
    return P.make(
        base_uri,
        slug,
        title=title,
        status=status,
        detail=detail,
        extensions={k: v for k, v in ext.items() if v is not None},
    )


def headline(p: Problem, *, waiting: bool = False) -> str:
    """First line the model reads: what happened and what to tell the user."""
    detail = (p.detail or p.title or "failed").rstrip(". ")
    steps = " ".join(str(s) for s in p.extensions.get("next_steps") or ())
    slug = p.type.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    if waiting:
        head = (
            f"WAITING FOR THE USER TO SIGN IN: {detail}. Tell the user this tool call needs "
            "them to be present, then stop; do not retry."
        )
    elif slug == PROBLEM_SKILL_NOT_LOADED:
        head = f"NOT LOADED: {detail}."
    elif slug == P.PROBLEM_TOOL_NOT_PERMITTED:
        head = f"BLOCKED (not permitted): {detail}."
    elif slug in ("credential-unavailable", PROBLEM_DOWNSTREAM_ERROR):
        head = f"TOOL UNAVAILABLE: {detail}. Tell the user; do not retry in a loop."
    else:
        head = f"FAILED: {detail}."
    return f"{head} {steps}".rstrip()


def model_text(p: Problem, *, waiting: bool = False) -> str:
    return P.with_problem(headline(p, waiting=waiting), p)
