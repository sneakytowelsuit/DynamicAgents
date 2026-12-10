"""RFC 9457 Problem Details builders (https://www.rfc-editor.org/rfc/rfc9457).

The `Problem` type and the gate slugs live in `core/types.py`; this module resolves type URIs
against `problems.base_uri` and builds problems for gate outcomes, HTTP errors and tool denials.

Decisions (see DESIGN.md "Errors as RFC 9457 Problem Details"):

* Titles are constants per type (RFC 9457 §3.1.3: a title must not vary between occurrences);
  the per-occurrence explanation goes in `detail`.
* `instance` is `urn:uuid:<uuid4>`, one per occurrence, so it can be quoted in a bug report and
  matched with the log line that carries the same id. It is never a guessable path.
* `retryable` (extension): approval-required and gate-timeout are retryable; gate-error is NOT
  (fail-closed: a config or predicate bug, retrying the same request hits the same bug);
  gate-denied/halted/policy are not, unless the gate author says so via `extensions`.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hollow.core.types import (
    PROBLEM_APPROVAL_REQUIRED,
    PROBLEM_GATE_DENIED,
    PROBLEM_GATE_ERROR,
    PROBLEM_GATE_HALTED,
    PROBLEM_GATE_TIMEOUT,
    PROBLEM_GATES_FAILED,
    PROBLEM_POLICY_DENIED,
    ApproverPolicy,
    GateOutcome,
    GateResult,
    Problem,
    Stage,
    Verdict,
)

DEFAULT_BASE_URI = "urn:hollow:problem:"

# Tool/ledger denials are not gates, so they have their own slugs (local to this module).
PROBLEM_TOOL_NOT_PERMITTED = "tool-not-permitted"
PROBLEM_SKILL_NOT_LOADED = "skill-not-loaded"  # bypass protection: skill files before load
PROBLEM_SKILL_UNAVAILABLE = "skill-unavailable"
# HTTP slugs
PROBLEM_NOT_FOUND = "not-found"
PROBLEM_CONFLICT = "conflict"
PROBLEM_FORBIDDEN = "forbidden"
PROBLEM_UNAUTHORIZED = "unauthorized"
PROBLEM_VALIDATION = "validation-error"
PROBLEM_BUSY = "session-busy"
PROBLEM_INTERNAL = "internal-error"
PROBLEM_BAD_REQUEST = "bad-request"
# identity (promoted from hollow.identity.problems)
PROBLEM_CREDENTIAL_UNAVAILABLE = "credential-unavailable"
PROBLEM_WAITING_FOR_USER = "waiting-for-user"
# approvals v2
PROBLEM_APPROVAL_SCHEDULED = "approval-scheduled"  # granted, effective later
PROBLEM_REREQUEST_LIMITED = "rerequest-limited"  # cooldown / cap reached

#: slug -> (stable title, default status, documentation)
CATALOG: dict[str, tuple[str, int, str]] = {
    PROBLEM_CREDENTIAL_UNAVAILABLE: (
        "Credential unavailable",
        502,
        "No credential could be obtained for the downstream server.",
    ),
    PROBLEM_WAITING_FOR_USER: (
        "Waiting for the user to return",
        401,
        "This action runs as the user and needs a fresh login; the session holds until then.",
    ),
    PROBLEM_APPROVAL_SCHEDULED: (
        "Approval scheduled",
        403,
        "Approved, but the grant takes effect later; the session resumes automatically then.",
    ),
    PROBLEM_REREQUEST_LIMITED: (
        "Re-request not allowed yet",
        409,
        "The re-request cooldown or per-session cap for this approval has been reached.",
    ),
    PROBLEM_GATE_HALTED: (
        "Request halted by a gate",
        403,
        "A gate in halt mode failed. The whole request ended.",
    ),
    PROBLEM_GATE_DENIED: (
        "Denied by a gate",
        403,
        "A gate said no. The model carries on without the skill.",
    ),
    PROBLEM_APPROVAL_REQUIRED: (
        "Approval required",
        403,
        "An ask-mode gate failed and a human approval is pending. Retry after it is granted.",
    ),
    PROBLEM_GATE_ERROR: (
        "Gate failed to evaluate",
        503,
        "A gate raised, returned a bad value, or is not registered. Fails closed; not retryable "
        "until the gate or its configuration is fixed.",
    ),
    PROBLEM_GATE_TIMEOUT: (
        "Gate timed out",
        504,
        "A gate exceeded gate_timeout_s. Fails closed; retrying may succeed.",
    ),
    PROBLEM_POLICY_DENIED: (
        "Denied by request policy",
        403,
        "The per-request allow/deny skill globs excluded the skill.",
    ),
    PROBLEM_GATES_FAILED: (
        "Several gates failed",
        403,
        "Aggregate of several failed gates; see the `problems` member.",
    ),
    PROBLEM_TOOL_NOT_PERMITTED: (
        "Tool not permitted",
        403,
        "The capability ledger does not permit this tool call; a skill may unlock it.",
    ),
    PROBLEM_SKILL_NOT_LOADED: (
        "Skill not loaded",
        403,
        "Skill files are readable only after the skill loads through the Skill tool.",
    ),
    PROBLEM_SKILL_UNAVAILABLE: (
        "Skill unavailable",
        404,
        "The skill does not exist or is hidden in this session.",
    ),
    PROBLEM_NOT_FOUND: ("Resource not found", 404, "The resource does not exist or is not yours."),
    PROBLEM_CONFLICT: ("Conflict", 409, "The request conflicts with the current state."),
    PROBLEM_FORBIDDEN: ("Forbidden", 403, "You are not allowed to do this."),
    PROBLEM_UNAUTHORIZED: ("Authentication required", 401, "Missing or invalid credentials."),
    PROBLEM_VALIDATION: (
        "Request validation failed",
        422,
        "The request body or parameters are invalid; see the `errors` member.",
    ),
    PROBLEM_BUSY: (
        "Session is busy",
        409,
        "Another turn is running in this session. Retry after the Retry-After delay.",
    ),
    PROBLEM_INTERNAL: (
        "Internal server error",
        500,
        "Something broke on our side. Quote the `instance` when reporting it.",
    ),
    PROBLEM_BAD_REQUEST: ("Bad request", 400, "The request is malformed."),
}

#: Members gate authors may not set through GateResult.problem_extensions. `retryable` is
#: deliberately NOT here: a gate knows best whether its failure is transient.
RESERVED = frozenset(Problem.STANDARD) | frozenset(
    {
        "category",
        "gate",
        "skill",
        "stage",
        "verdict",
        "on_deny",
        "approval_id",
        "approvers",
        "approvable",
        "next_steps",
        "session_id",
        "request_id",
        "problems",
        "tool",
        "scope",
    }
)

_ABSOLUTE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def problem_type_uri(base: str, slug_or_ref: str) -> str:
    """Absolute URIs pass through unchanged; slugs / relative paths resolve against `base`."""
    ref = slug_or_ref.strip()
    if _ABSOLUTE.match(ref):
        return ref
    if "//" in base:  # hierarchical (https://host/api/problems/): RFC 3986 resolution
        from urllib.parse import urljoin

        return urljoin(base if base.endswith("/") else base + "/", ref)
    return base + ref.lstrip("/")  # opaque (urn:hollow:problem:)


def new_instance() -> str:
    return f"urn:uuid:{uuid.uuid4()}"


def make(
    base_uri: str,
    slug: str,
    *,
    detail: str | None = None,
    status: int | None = None,
    title: str | None = None,
    instance: str | None = None,
    extensions: Mapping[str, Any] | None = None,
) -> Problem:
    cat_title, cat_status, _ = CATALOG.get(slug, (None, 500, ""))
    return Problem(
        problem_type_uri(base_uri, slug),
        title or cat_title or slug,
        status or cat_status,
        detail,
        instance or new_instance(),
        {k: v for k, v in (extensions or {}).items() if k not in Problem.STANDARD},
    )


@dataclass(frozen=True)
class EngineGateResult(GateResult):
    """A GateResult built by the gate engine itself (approval state: scheduled, rejected,
    awaiting review). Unlike a gate author's result its `next_steps` extension is honoured."""


# -- gates ------------------------------------------------------------------------------

_CATEGORY_SLUG = {
    "halted": PROBLEM_GATE_HALTED,
    "denied": PROBLEM_GATE_DENIED,
    "approval_required": PROBLEM_APPROVAL_REQUIRED,
    "error": PROBLEM_GATE_ERROR,
    "timeout": PROBLEM_GATE_TIMEOUT,
    "policy": PROBLEM_POLICY_DENIED,
}
_RETRYABLE = {"approval_required": True, "timeout": True}


def gate_category(outcome: GateOutcome, *, errored: str | None = None) -> str:
    """halted|denied|approval_required|error|timeout|policy. `errored` is "error"/"timeout"
    when the engine knows the predicate itself failed (those win over halted: more specific)."""
    if outcome.result.verdict is Verdict.PENDING:
        return "approval_required"
    if errored in ("error", "timeout"):
        return errored
    if outcome.gate == "policy":
        return "policy"
    from hollow.core.types import OnDeny

    return "halted" if outcome.on_deny is OnDeny.HALT else "denied"


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def _who_can_approve(approvers: ApproverPolicy | None) -> str:
    if approvers is None:
        return "an approver"
    parts = [f"{_article(r)} {r}" for r in sorted(approvers.roles)]
    if approvers.min_level:
        parts.append(f"{_article(approvers.min_level)} {approvers.min_level} or above")
    return ", or ".join(parts) or "an approver"


def _who_can_do(required: Any) -> str | None:
    """'the role 'oncall'' / 'level 'manager' or above' from a gate's `required` extension."""
    if not isinstance(required, Mapping):
        return None
    roles = [str(r) for r in required.get("roles") or ()]
    level = required.get("min_level")
    parts = []
    if roles:
        parts.append(
            ("the role " if len(roles) == 1 else "one of the roles ")
            + ", ".join(f"'{r}'" for r in roles)
        )
    if level:
        parts.append(f"level '{level}' or above")
    return " or ".join(parts) or None


def _next_steps(cat: str, required: Any, approvers: ApproverPolicy | None) -> list[str]:
    """What the user can do about this failure (short, user-facing; also quoted to the model)."""
    if cat == "approval_required":
        return [
            f"Waiting for approval from: {_who_can_approve(approvers)}. "
            "You'll be notified here when it's decided."
        ]
    if cat in ("error", "timeout"):
        return [
            "This is a system problem, not a permissions issue — "
            "try again later or contact an admin."
        ]
    if cat == "policy":
        return [
            "This can't be approved. This request's policy excludes it — "
            "start a request without that restriction, or ask an admin."
        ]
    who = _who_can_do(required)
    if who:
        return [
            f"This can't be approved. Only users with {who} can do this — ask one of them "
            "to run it, or ask an admin to grant you access."
        ]
    return [
        "This can't be approved. Ask an admin if you think you should have access, "
        "or choose a different approach."
    ]


def gate_problem(
    outcome: GateOutcome,
    *,
    stage: Stage | str,
    skill: str | None,
    base_uri: str = DEFAULT_BASE_URI,
    session_id: str | None = None,
    request_id: str | None = None,
    approvers: ApproverPolicy | None = None,
    category: str | None = None,
    tool: str | None = None,
    scope: str | None = None,
) -> Problem:
    """The Problem for one non-ALLOW gate outcome (TOOL stage: `tool` names the tool; `scope`
    is what an approval would cover, "call" or "tool"). `category` defaults to what the outcome
    itself shows (the engine passes error/timeout, which an outcome cannot show)."""
    res = outcome.result
    cat = category or gate_category(outcome)
    slug = _CATEGORY_SLUG[cat]
    title, status, _ = CATALOG[slug]
    type_uri = problem_type_uri(base_uri, slug)
    trusted = isinstance(res, EngineGateResult)  # engine-built (approvals v2): may set next_steps
    if res.problem_type:
        type_uri = problem_type_uri(base_uri, res.problem_type)
        title = (
            CATALOG[res.problem_type][0]
            if trusted and res.problem_type in CATALOG
            else f"Gate '{outcome.gate}' failed"  # stable per gate; type is gate-specific
        )
    ext: dict[str, Any] = {
        "category": cat,
        "gate": outcome.gate,
        "skill": skill,
        "stage": stage.value if isinstance(stage, Stage) else str(stage),
        "verdict": res.verdict.value,
        "on_deny": outcome.on_deny.value,
        "retryable": _RETRYABLE.get(cat, False),
        "approvable": cat == "approval_required",
        "session_id": session_id,
        "request_id": request_id,
    }
    if tool is not None:
        ext["tool"] = tool
        if cat == "approval_required":
            ext["scope"] = scope
    if cat == "approval_required":
        ext["approval_id"] = res.approval_id
        if approvers is not None:
            ext["approvers"] = {
                "roles": sorted(approvers.roles),
                "min_level": approvers.min_level,
                "allow_self": approvers.allow_self,
            }
    for k, v in res.problem_extensions.items():
        if k not in RESERVED:
            ext[k] = v
    ext["next_steps"] = _next_steps(cat, ext.get("required"), approvers)
    if trusted and res.problem_extensions.get("next_steps"):
        ext["next_steps"] = list(res.problem_extensions["next_steps"])
    ext = {k: v for k, v in ext.items() if v is not None}
    return Problem(type_uri, title, status, res.reason, new_instance(), ext)


# -- HTTP / tool builders -----------------------------------------------------------------


def not_found(detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI) -> Problem:
    return make(base_uri, PROBLEM_NOT_FOUND, detail=detail)


def conflict(detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI, **ext: Any) -> Problem:
    return make(base_uri, PROBLEM_CONFLICT, detail=detail, extensions=ext)


def forbidden(
    detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI, **ext: Any
) -> Problem:
    return make(base_uri, PROBLEM_FORBIDDEN, detail=detail, extensions=ext)


def unauthorized(detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI) -> Problem:
    return make(base_uri, PROBLEM_UNAUTHORIZED, detail=detail)


def validation(
    detail: str | None = None,
    errors: list[dict[str, Any]] | None = None,
    *,
    base_uri: str = DEFAULT_BASE_URI,
) -> Problem:
    return make(base_uri, PROBLEM_VALIDATION, detail=detail, extensions={"errors": errors or []})


def busy(detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI, retry_after_s: int = 5):
    return make(
        base_uri,
        PROBLEM_BUSY,
        detail=detail,
        extensions={"retryable": True, "retry_after_s": retry_after_s},
    )


def internal(*, base_uri: str = DEFAULT_BASE_URI, instance: str | None = None) -> Problem:
    """No internals leaked: the detail is generic; the instance ties to the server log."""
    return make(
        base_uri, PROBLEM_INTERNAL, detail="An unexpected error occurred.", instance=instance
    )


def http_problem(
    status: int, detail: str | None = None, *, base_uri: str = DEFAULT_BASE_URI
) -> Problem:
    """Map any HTTP status: known statuses get hollow types, others `about:blank` with the
    HTTP reason phrase as title (RFC 9457 §4.2.1)."""
    slug = {
        400: PROBLEM_BAD_REQUEST,
        401: PROBLEM_UNAUTHORIZED,
        403: PROBLEM_FORBIDDEN,
        404: PROBLEM_NOT_FOUND,
        409: PROBLEM_CONFLICT,
        422: PROBLEM_VALIDATION,
        500: PROBLEM_INTERNAL,
    }.get(status)
    if slug:
        p = make(base_uri, slug, detail=detail, status=status)
        return p
    from http import HTTPStatus

    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = "Error"
    return Problem("about:blank", phrase, status, detail, new_instance())


def tool_problem(
    slug: str,
    detail: str,
    *,
    base_uri: str = DEFAULT_BASE_URI,
    session_id: str | None = None,
    request_id: str | None = None,
    **ext: Any,
) -> Problem:
    ext.update(session_id=session_id, request_id=request_id)
    return make(
        base_uri,
        slug,
        detail=detail,
        extensions={k: v for k, v in ext.items() if v is not None},
    )


# -- model-facing text ----------------------------------------------------------------------

MAX_MODEL_PROBLEMS = 3


def model_headline(p: Problem) -> str:
    """The unambiguous first sentence(s) of a gate denial for the model: BLOCKED (cannot be
    approved) vs WAITING FOR APPROVAL, then the specific reason and the next step."""
    x = p.extensions
    detail = (p.detail or p.title or "denied").rstrip(". ")
    steps = " ".join(str(s) for s in x.get("next_steps") or ())
    if x.get("rejected"):
        head = f"REJECTED by an approver: {detail}."
    elif x.get("category") == "approval_required" or x.get("approvable") is True:
        head = f"WAITING FOR APPROVAL (approval id {x.get('approval_id', 'unknown')}): {detail}."
    elif x.get("category") in ("error", "timeout"):
        head = f"BLOCKED (cannot be approved; system problem): {detail}."
    else:
        head = f"BLOCKED (cannot be approved): {detail}."
    return f"{head} {steps}".rstrip()


def problem_for_model(p: Problem) -> str:
    """Compact JSON for the denial text the model receives. Drops `instance`; reduces the
    `problems` list to type/gate/detail, or to a count when there are more than 3."""
    d = p.to_dict()
    d.pop("instance", None)
    many = d.pop("problems", None)
    if many:
        if len(many) > MAX_MODEL_PROBLEMS:
            d["problems_count"] = len(many)
        else:
            d["problems"] = [{k: m[k] for k in ("type", "gate", "detail") if k in m} for m in many]
    return json.dumps(d, separators=(",", ":"), default=str)


def with_problem(text: str, p: Problem) -> str:
    return f"{text}\nproblem+json: {problem_for_model(p)}"
