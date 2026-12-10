"""Identity problem types (RFC 9457), local to hollow.identity.

NOTE FOR THE LEAD: `core/problems.py` is owned by core, so these slugs live here for now. Promote
`PROBLEM_CREDENTIAL_UNAVAILABLE` and `PROBLEM_WAITING_FOR_USER` into core/problems.py (CATALOG)
when convenient. We reuse `problems.make()`, which falls back to the slug as the title when the
slug is not in the catalog, so we pass an explicit stable `title` (RFC 9457: titles are constant
per type; only `detail` varies).
"""

from __future__ import annotations

from hollow.core.problems import (  # noqa: E402  (promoted to core; re-exported here)
    DEFAULT_BASE_URI,
    PROBLEM_CREDENTIAL_UNAVAILABLE,
    PROBLEM_WAITING_FOR_USER,
    make,
)
from hollow.core.types import Problem

_TITLES = {
    PROBLEM_CREDENTIAL_UNAVAILABLE: ("Credential unavailable", 502),
    PROBLEM_WAITING_FOR_USER: ("Waiting for the user to return", 401),
}


def credential_unavailable(
    detail: str, *, base_uri: str = DEFAULT_BASE_URI, retryable: bool = False, **ext: object
) -> Problem:
    title, status = _TITLES[PROBLEM_CREDENTIAL_UNAVAILABLE]
    return make(
        base_uri,
        PROBLEM_CREDENTIAL_UNAVAILABLE,
        title=title,
        status=status,
        detail=detail,
        extensions={"retryable": retryable, **ext},
    )


def waiting_for_user(detail: str, *, base_uri: str = DEFAULT_BASE_URI, **ext: object) -> Problem:
    title, status = _TITLES[PROBLEM_WAITING_FOR_USER]
    return make(
        base_uri,
        PROBLEM_WAITING_FOR_USER,
        title=title,
        status=status,
        detail=detail,
        extensions={
            "retryable": True,
            "next_steps": ["Open the session while signed in; it continues automatically."],
            **ext,
        },
    )
