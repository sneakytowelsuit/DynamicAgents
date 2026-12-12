"""Actionable denials (SEP-2643 / ext-auth `io.modelcontextprotocol/actionable-denials`) and the
out-of-band-approval dispositions (SEP-2848), as `_meta` payloads.

Every refusal the gateway makes on authorization grounds carries the envelope next to hollow's
own model text. The envelope never names approvers or anyone else (hints MUST NOT disclose what
itself needs authorization); the model text keeps hollow's existing sanitized wording.
"""

from __future__ import annotations

from typing import Any, Literal

ENVELOPE_KEY = "io.modelcontextprotocol/actionable-denials"
DISPOSITION_KEY = "io.modelcontextprotocol/tool-approval-disposition"
TASKS_EXT = "io.modelcontextprotocol/tasks"
ACTIONABLE_DENIALS_EXT = ENVELOPE_KEY  # the extension shares its identifier with the _meta key

Remediation = Literal["available", "unavailable", "undisclosed"]

# Dispositions (SEP-2848 "Lifecycle and Task Status")
EXECUTED = "approved-executed"
DENIED = "denied-not-executed"
EXEC_ERROR = "execution-error"
NOT_EXECUTED = "approved-not-executed"
UNKNOWN = "outcome-unknown"


def hint_task() -> dict[str, Any]:
    return {"type": "task"}


def hint_load_skill(skill: str) -> dict[str, Any]:
    """Hollow-defined hint (clients ignore hint types they do not know): call the gateway's
    `load_skill` tool for `skill` first, then retry."""
    return {"type": "hollow.load_skill", "tool": "load_skill", "arguments": {"skill": skill}}


def envelope(remediation: Remediation, hints: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The `_meta` mapping carrying the envelope. `remediationHints` only with `available`."""
    env: dict[str, Any] = {"reason": "insufficient_authorization", "remediation": remediation}
    if hints and remediation == "available":
        env["remediationHints"] = hints
    return {ENVELOPE_KEY: env}


def split_problem(text: str) -> str:
    """The model text without its trailing `problem+json:` line (for a task's statusMessage)."""
    head, _, _ = text.partition("\nproblem+json:")
    return head
