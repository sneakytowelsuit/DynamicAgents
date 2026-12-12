"""Core contracts for hollow.

This module is the *shared contract* between every part of the system (core, routers,
harness adapters, web service, workflows). It must stay free of any harness or model
provider import. Change it deliberately: everything else is built against it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Skills (Agent Skills spec: https://agentskills.io/specification)
# ---------------------------------------------------------------------------

#: Extension keys hollow reads from the spec's `metadata` map (string -> string).
#: Kept under `metadata` so SKILL.md files stay spec-valid for any other client.
META_REQUIRES = "hollow-requires"  # space-separated gate names, e.g. "on_vpn git_clean"
META_ON_DENY = "hollow-on-deny"  # "deny" | "halt" | "ask" — overrides each gate's default
META_TRIGGERS = "hollow-triggers"  # Python regex (case-insensitive) for the free router layer
#: Per-tool gates a skill adds (docs/wave4.md §3): space-separated `<tool>=<gate>[,<gate>...]`
#: pairs, e.g. "mcp__tickets__close_stale_tickets=bulk_close_approved". A skill can only ADD
#: tool gates; operator-declared ones (hollow.yaml) always apply as well.
META_TOOL_REQUIRES = "hollow-tool-requires"


@dataclass(frozen=True)
class SkillManifest:
    """Level-1 disclosure: everything known about a skill without loading its body."""

    name: str
    description: str
    source: str  # SkillSource.name that produced it
    license: str | None = None
    compatibility: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()  # parsed from spec `allowed-tools` (space-separated)
    # hollow extensions, parsed from `metadata`
    requires: tuple[str, ...] = ()
    on_deny: OnDeny | None = None
    triggers: str | None = None
    # sha256 over the bundle's files (path-sorted). Approvals pin it: a skill edited while an
    # approval waits must not inherit that approval.
    digest: str | None = None
    # tool full name (mcp__<server>__<tool> or a harness tool like "Bash") -> gate names,
    # parsed from META_TOOL_REQUIRES. Operator tool gates are merged in by the engine.
    tool_requires: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillBundle:
    """Level-2/3 disclosure: the skill's files, relative to the skill root."""

    manifest: SkillManifest
    files: Mapping[str, bytes]  # e.g. {"SKILL.md": b"...", "scripts/run.py": b"..."}


@runtime_checkable
class SkillSource(Protocol):
    """Where skills come from. Local dir today; S3 / database / git are stubbed."""

    name: str

    async def list_skills(self) -> Sequence[SkillManifest]: ...

    async def fetch(self, name: str) -> SkillBundle: ...


# ---------------------------------------------------------------------------
# Identity, policy, request context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """Who is asking. Populated from OIDC claims by the web layer; a local user in the REPL."""

    subject: str
    name: str | None = None
    email: str | None = None
    roles: frozenset[str] = frozenset()
    claims: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RoleHierarchy:
    """Ordered job levels, lowest first (e.g. user < senior < manager < director < admin).

    Holding a level implies every level below it. Functional roles (`oncall`, `dba`, ...) are
    plain roles outside the hierarchy. IdP-agnostic: the IdP may also model this with composite
    roles, and expanding twice is harmless."""

    levels: tuple[str, ...] = ("user", "senior", "manager", "director", "admin")

    def rank(self, level: str) -> int:
        try:
            return self.levels.index(level)
        except ValueError as e:
            raise ValueError(f"unknown level {level!r}; known: {', '.join(self.levels)}") from e

    def level_of(self, roles: frozenset[str] | set[str]) -> str | None:
        held = [lvl for lvl in self.levels if lvl in roles]
        return held[-1] if held else None

    def meets(self, roles: frozenset[str] | set[str], level: str) -> bool:
        mine = self.level_of(roles)
        return mine is not None and self.rank(mine) >= self.rank(level)

    def expand(self, roles: frozenset[str] | set[str]) -> frozenset[str]:
        mine = self.level_of(roles)
        if mine is None:
            return frozenset(roles)
        return frozenset(roles) | frozenset(self.levels[: self.rank(mine) + 1])


@dataclass(frozen=True)
class ApproverPolicy:
    """Who may decide an approval for a gate. This is per *gate*, not a global role: the
    requester is simply whoever triggered it. A principal qualifies if it holds ANY of `roles`
    OR its level meets `min_level`. With neither set, nobody qualifies (fail closed)."""

    roles: frozenset[str] = frozenset()
    min_level: str | None = None
    allow_self: bool = False  # may the requester approve their own request?


@dataclass(frozen=True)
class Policy:
    """Per-request policy supplied by the caller (CLI flags, API body).

    EVERYTHING here is untrusted client input. `allow_skills`/`deny_skills` can only narrow:
    they are checked before any gate runs and a pass never skips a gate. `client_hints` is
    free-form data the caller chose; a gate may use it to *restrict* or to tune behaviour, but
    must never grant access, skip an approval or raise a privilege because of it. Anything a
    gate may grant on lives in `RequestContext.trusted`."""

    allow_skills: tuple[str, ...] = ("*",)  # fnmatch globs; deny wins
    deny_skills: tuple[str, ...] = ()
    client_hints: Mapping[str, Any] = field(default_factory=dict)  # UNTRUSTED, caller-supplied


def server_trusted(
    principal: Principal, operator: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The trusted attribute set a server builds for a request: the authenticated principal
    plus operator config. Never include anything from a request body."""
    return {
        **(operator or {}),
        "subject": principal.subject,
        "roles": sorted(principal.roles),
    }


@dataclass
class RequestContext:
    """Everything a gate may look at. One per request (turn); session-scoped state is by id."""

    session_id: str
    request_id: str
    principal: Principal
    prompt: str
    policy: Policy = field(default_factory=Policy)
    approvals: ApprovalStore | None = None
    rbac: RoleHierarchy = field(default_factory=RoleHierarchy)
    extra: dict[str, Any] = field(default_factory=dict)
    #: TRUSTED, server-set attributes: set by hollow or the operator, never copied from a
    #: request body. A gate may grant on these (and on `principal`). Populated by the host.
    trusted: Mapping[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


class Stage(StrEnum):
    PRECONDITION = "precondition"  # before any model/router call
    ROUTE = "route"  # after the router predicts skills, before the main model runs
    LOAD = "load"  # the harness is trying to load a skill (Skill tool call)
    TOOL = "tool"  # a tool call (gateway for MCP/skill tools; harness hook for built-ins)


class Verdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    PENDING = "pending"  # waiting on something external (human approval); may take weeks


class OnDeny(StrEnum):
    DENY = "deny"  # refuse this skill; the model sees the reason and carries on
    HALT = "halt"  # end the whole request with the reason
    ASK = "ask"  # open an approval for this session; skill unavailable until granted


@dataclass(frozen=True)
class GateResult:
    verdict: Verdict
    reason: str | None = None  # always set for DENY/PENDING; surfaced to the model and user
    approval_id: str | None = None
    # RFC 9457 extension points for gate authors: a custom problem `type` (URI reference;
    # relative values are resolved against `problems.base_uri`) and extra members. Standard
    # members (type/title/status/detail/instance) can't be overridden via `problem_extensions`.
    problem_type: str | None = None
    problem_extensions: Mapping[str, Any] = field(default_factory=dict)
    # Names of alternative skills the gate suggests when it denies. Hollow validates them where
    # it renders the denial (must be visible to the session, not the denied skill; max 3) and
    # words the suggestion itself; the suggested skill still goes through its own load gates.
    # Ignored for PENDING and halting denials.
    suggest: tuple[str, ...] = ()
    # DENY only: may an approval open for this denial? False = a plain refusal even when the gate
    # runs in ASK mode (e.g. a policy server said the denial cannot be requested).
    approvable: bool = True
    # DENY, approvable only: who may approve THIS denial (e.g. from a policy annotation). None =
    # the gate's own `approvers`, else the engine default.
    approvers: ApproverPolicy | None = None

    @classmethod
    def allow(cls) -> GateResult:
        return cls(Verdict.ALLOW)

    @classmethod
    def deny(
        cls,
        reason: str,
        *,
        problem_type: str | None = None,
        extensions: Mapping[str, Any] | None = None,
        suggest: Sequence[str] = (),
        approvable: bool = True,
        approvers: ApproverPolicy | None = None,
    ) -> GateResult:
        return cls(
            Verdict.DENY,
            reason,
            None,
            problem_type,
            dict(extensions or {}),
            (suggest,) if isinstance(suggest, str) else tuple(suggest),
            approvable,
            approvers,
        )

    @classmethod
    def pending(cls, reason: str, approval_id: str) -> GateResult:
        return cls(Verdict.PENDING, reason, approval_id)


@dataclass(frozen=True)
class Problem:
    """RFC 9457 Problem Details. Serialised with `to_dict()`: standard members plus
    `extensions` flattened at the top level (RFC 9457 §3.2), None members omitted.
    Media type when sent over HTTP: PROBLEM_MEDIA_TYPE."""

    type: str = "about:blank"  # URI reference identifying the problem kind
    title: str | None = None  # short, human-readable summary of the TYPE (stable per type)
    status: int | None = None  # the HTTP status this maps to (advisory inside events)
    detail: str | None = None  # explanation specific to THIS occurrence
    instance: str | None = None  # URI reference identifying this occurrence
    extensions: Mapping[str, Any] = field(default_factory=dict)

    STANDARD = frozenset({"type", "title", "status", "detail", "instance"})

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {k: v for k, v in self.extensions.items() if k not in self.STANDARD}
        for k in ("type", "title", "status", "detail", "instance"):
            v = getattr(self, k)
            if v is not None:
                out[k] = v
        return out


PROBLEM_MEDIA_TYPE = "application/problem+json"

#: Problem type slugs (appended to `problems.base_uri`). Clients switch on the full `type`.
PROBLEM_GATE_DENIED = "gate-denied"  # a gate said no; model continues without the skill
PROBLEM_GATE_HALTED = "gate-halted"  # a halt-mode gate said no; the request ended
PROBLEM_APPROVAL_REQUIRED = "approval-required"  # ask-mode gate; approval pending
PROBLEM_GATE_ERROR = "gate-error"  # predicate raised / bad return / unknown gate (fail closed)
PROBLEM_GATE_TIMEOUT = "gate-timeout"  # predicate exceeded gate_timeout_s (fail closed)
PROBLEM_POLICY_DENIED = "policy-denied"  # per-request allow/deny globs excluded the skill
PROBLEM_GATES_FAILED = "gates-failed"  # aggregate; see Decision.problem()


@dataclass(frozen=True)
class ToolCall:
    """The call a TOOL-stage gate is judging. `args` are visible to predicates. Approvers see
    only the fields the operator declared (`approver_fields`) plus the requester's summary."""

    name: str  # full harness name (ToolNaming.full(server, tool)), or e.g. "Bash"
    args: Mapping[str, Any] = field(default_factory=dict)
    args_digest: str = ""  # sha256 of canonical JSON args (gateway.app.args_digest)
    server: str | None = None  # MCP server name; None for harness built-ins
    tool: str | None = None  # the bare tool name on `server` (None for built-ins)


@dataclass(frozen=True)
class GateContext:
    stage: Stage
    request: RequestContext
    skill: SkillManifest | None  # None for global preconditions
    tool: ToolCall | None = None  # set only at Stage.TOOL
    # Set by the engine only for a GateSpec with `reevaluate=True`: the granted, unused,
    # unexpired approval for this very request. The predicate presents it to its policy server,
    # which decides afresh (the approval is an input, not a bypass).
    approval: Approval | None = None


#: A gate predicate. Returning a bare bool is allowed: False maps to DENY with the gate's
#: declared `message`. Sync or async.
GatePredicate = Callable[[GateContext], "bool | GateResult | Awaitable[bool | GateResult]"]


@dataclass(frozen=True)
class GateSpec:
    name: str
    predicate: GatePredicate
    on_deny: OnDeny = OnDeny.DENY
    message: str | None = None  # default reason when the predicate returns False
    description: str | None = None
    approvers: ApproverPolicy | None = None  # ASK mode: who may approve (None -> engine default)
    # TOOL stage, ASK mode: what a grant covers. "call" = these exact args, used once;
    # "tool" = any args to this tool for the rest of the session (until the grant expires).
    scope: ApprovalScope = "call"
    # ASK mode: a grant does not itself allow. The engine hands the grant to the predicate
    # (`GateContext.approval`) and the predicate's fresh verdict stands (AuthZEN ARAP style).
    reevaluate: bool = False


@dataclass(frozen=True)
class GateOutcome:
    """One gate's evaluation."""

    gate: str
    result: GateResult
    on_deny: OnDeny  # effective mode (skill override applied)
    problem: Problem | None = None  # set by the engine for every non-ALLOW outcome


@dataclass(frozen=True)
class Decision:
    """Aggregate over all gates that apply to one skill (or the preconditions) at one stage.

    Precedence: any HALT-mode failure -> HALT; else any DENY -> DENY; else any PENDING ->
    PENDING; else ALLOW. `outcomes` keeps every individual result so reasons can be shown.
    """

    stage: Stage
    skill: str | None
    verdict: Verdict
    halt: bool
    outcomes: tuple[GateOutcome, ...]
    # TOOL stage, ALLOW: ids of `call`-scope grants this decision relies on. The enforcement
    # point consumes them right before acting (GateEngine.consume); see docs/wave4.md section 3.
    consume: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW

    @property
    def reasons(self) -> list[str]:
        return [
            o.result.reason
            for o in self.outcomes
            if o.result.reason and o.result.verdict is not Verdict.ALLOW
        ]

    #: Urgency for choosing the primary problem (lower = more urgent). Keyed by the
    #: `category` extension the engine sets on every gate problem.
    _URGENCY = {
        "halted": 0,
        "timeout": 1,
        "error": 1,
        "policy": 2,
        "denied": 3,
        "approval_required": 4,
    }

    def problem(self) -> Problem | None:
        """The decision as ONE RFC 9457 problem, or None when allowed.

        RFC 9457 §3 recommends returning the most relevant/urgent problem when several occur:
        the primary is chosen by urgency (halted > timeout/error > policy > denied >
        approval_required). With >1 failures, the extension member `problems` lists every
        individual problem (as dicts) so nothing is lost."""
        probs = [o.problem for o in self.outcomes if o.problem is not None]
        if not probs:
            return None
        probs.sort(key=lambda p: self._URGENCY.get(str(p.extensions.get("category")), 9))
        primary = probs[0]
        if len(probs) == 1:
            return primary
        ext = {**primary.extensions, "problems": [p.to_dict() for p in probs]}
        return Problem(
            primary.type, primary.title, primary.status, primary.detail, primary.instance, ext
        )


# ---------------------------------------------------------------------------
# Approvals (long-running gates). In-memory now; Temporal-backed in phase 3.
# ---------------------------------------------------------------------------


#: What a tool-stage approval covers (GateSpec.scope).
ApprovalScope = Literal["call", "tool"]
#: "gate": a gate on behalf of a session. "skill_update": an operator review of a held remote
#: skill version (docs/wave4.md §2); its session_id is SKILL_UPDATE_SESSION_PREFIX + source.
ApprovalKind = Literal["gate", "skill_update"]
SKILL_UPDATE_SESSION_PREFIX = "skill-source:"


class ApprovalState(StrEnum):
    REQUESTED = "requested"
    GRANTED = "granted"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Approval:
    id: str
    session_id: str
    skill: str | None
    gate: str
    reason: str
    requested_by: str  # Principal.subject
    approvers: ApproverPolicy = field(default_factory=ApproverPolicy)  # snapshot at request time
    state: ApprovalState = ApprovalState.REQUESTED
    decided_by: str | None = None
    note: str | None = None
    skill_digest: str | None = None  # SkillManifest.digest at request time
    created_at: float | None = None  # epoch seconds
    expires_at: float | None = None  # a GRANTED approval past this is treated as absent
    # --- approvals v2 (docs/approvals-v2.md) ---
    decision_deadline: float | None = None  # REQUESTED past this -> EXPIRED (sweeper)
    effective_at: float | None = None  # GRANTED but not active before this (scheduled grant)
    supersedes: str | None = None  # re-request chain: the rejected/expired approval it follows
    justification: str | None = None  # requester's note on a re-request (approvers see it)
    via_standing: str | None = None  # auto-granted by this StandingApproval id
    summary: str | None = None  # what approvers see INSTEAD of the prompt
    summary_source: Literal["model", "requester", "template"] | None = None
    shared: bool = True  # False: requester hasn't released it to approvers yet
    # --- wave 4 (docs/wave4.md) ---
    kind: ApprovalKind = "gate"
    tool: str | None = None  # TOOL-stage approvals: the tool full name
    args_digest: str | None = None  # scope "call": bound to these exact args
    consumed_at: float | None = None  # scope "call": a used grant no longer counts
    # TOOL-stage: the operator-declared argument fields (`approver_fields`) of the call that
    # opened this request, verbatim (truncated). Approvers see this; undeclared args never.
    call_details: Mapping[str, Any] | None = None
    # scope "call": the FULL arguments the grant is bound to (SEP-2848 call binding). Server-side
    # only: approvers see `call_details`, never this. `args_digest` is just the lookup index;
    # consume compares these (as JSON values, RFC 8785) against the call being made.
    args: Mapping[str, Any] | None = field(default=None, repr=False)  # never logged


@runtime_checkable
class ApprovalStore(Protocol):
    """Approvals are scoped to a session: a grant in session A never unlocks session B."""

    async def request(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        reason: str,
        requested_by: str,
        approvers: ApproverPolicy,
        skill_digest: str | None = None,
        expires_at: float | None = None,
        decision_deadline: float | None = None,
        supersedes: str | None = None,
        justification: str | None = None,
        summary: str | None = None,
        summary_source: Literal["model", "requester", "template"] | None = None,
        shared: bool = True,
        kind: ApprovalKind = "gate",
        tool: str | None = None,
        args_digest: str | None = None,
        call_details: Mapping[str, Any] | None = None,
        args: Mapping[str, Any] | None = None,
    ) -> Approval:
        """Idempotent while a REQUESTED approval exists for the key
        (session, skill, gate, tool, args_digest). `kind` is stored, not part of the key."""
        ...

    async def get(self, approval_id: str) -> Approval | None: ...

    async def find(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        tool: str | None = None,
        args_digest: str | None = None,
    ) -> Approval | None:
        """Most recent approval for exactly that key (None tool/args match only None)."""
        ...

    async def consume(self, approval_id: str, *, at: float) -> Approval:
        """Mark a GRANTED, not-yet-consumed approval as used (scope "call"). Atomic: of two
        concurrent callers exactly one succeeds; the other gets ValueError. KeyError if unknown."""
        ...

    async def decide(
        self,
        approval_id: str,
        *,
        granted: bool,
        decided_by: str,
        note: str | None = None,
        effective_at: float | None = None,
        expires_at: float | None = None,
        via_standing: str | None = None,
    ) -> Approval:
        """Raw state change, no authorization. Callers go through hollow.core.rbac.decide()."""
        ...

    async def list_pending(self) -> Sequence[Approval]:
        """All REQUESTED approvals across sessions (for approver inboxes)."""
        ...

    async def expire_due(self, now: float) -> Sequence[Approval]:
        """Sweeper: mark REQUESTED approvals whose decision_deadline <= now as EXPIRED (falling
        back to expires_at for approvals created before v2); return them."""
        ...

    async def update_summary(
        self,
        approval_id: str,
        *,
        summary: str,
        source: Literal["model", "requester", "template"],
        shared: bool,
    ) -> Approval:
        """Only while REQUESTED. Raises ValueError otherwise."""
        ...

    async def extend_deadline(self, approval_id: str, *, deadline: float, by: str) -> Approval:
        """Only while REQUESTED; deadline must move later. Recorded via note/audit by caller."""
        ...

    async def set_reminder(self, approval_id: str, *, approver: str, remind_at: float) -> None:
        """Per-approver snooze ("decide later"). Replaces that approver's previous reminder."""
        ...

    async def list_reminders(self, approver: str) -> Mapping[str, float]:
        """approval_id -> remind_at for this approver's pending reminders ('snoozed until …')."""
        ...

    async def due_reminders(self, now: float) -> Sequence[tuple[str, str, float]]:
        """(approval_id, approver, remind_at) that are due; each returned once (then cleared)."""
        ...

    async def list_for_session(self, session_id: str) -> Sequence[Approval]: ...


# ---------------------------------------------------------------------------
# Routing (predict which skills a request needs, before the main model runs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SkillPrediction:
    skill: str
    probability: float  # 0..1, backend-calibrated where possible
    backend: str  # "triggers" | "jev" | "llm:<model>" | ...


@dataclass(frozen=True)
class RouteResult:
    predictions: tuple[SkillPrediction, ...]  # sorted desc by probability, above threshold
    backend: str
    detail: Mapping[str, Any] = field(default_factory=dict)  # raw scores, usage, latency


@runtime_checkable
class Router(Protocol):
    name: str

    async def route(
        self, prompt: str, skills: Sequence[SkillManifest], ctx: RequestContext
    ) -> RouteResult: ...


# ---------------------------------------------------------------------------
# Capabilities: skills unlock tools (spec `allowed-tools`, experimental)
# ---------------------------------------------------------------------------


@runtime_checkable
class CapabilityLedger(Protocol):
    """Per-session record of which tools are permitted. Base tools + tools unlocked by
    skills that loaded successfully. Patterns follow the spec examples: `Read`,
    `Bash(git:*)` (tool name + optional argument prefix pattern)."""

    def base_tools(self) -> frozenset[str]: ...

    def unlock(self, skill: SkillManifest) -> None: ...

    def unlocked_by(self) -> Mapping[str, tuple[str, ...]]: ...  # skill -> patterns

    def permits(self, tool_name: str, tool_input: Mapping[str, Any]) -> bool: ...


@dataclass(frozen=True)
class LedgerEntry:
    """One skill a session has loaded: the tool patterns it unlocked (its `allowed-tools`)."""

    skill: str
    patterns: tuple[str, ...]
    digest: str | None = None  # SkillManifest.digest at load time
    loaded_at: float = 0.0


@runtime_checkable
class LedgerStore(Protocol):
    """Durable session ledger (docs/mcp-compliance.md): which skills a hollow session loaded
    and which tools each unlocked. The Claude adapter and the gateway both read and write it,
    so the gateway needs no warm harness session. Keyed by the hollow session id; `owner` is the
    session owner's subject (the gateway checks it against the capability token's `sub`).
    `call`-scope approval use is recorded on the approval itself (`Approval.consumed_at`)."""

    async def load(self, session_id: str) -> Sequence[LedgerEntry]: ...

    async def record(self, session_id: str, owner: str, entry: LedgerEntry) -> None:
        """Upsert one loaded skill (idempotent)."""
        ...

    async def revoke(self, session_id: str, skill: str) -> None:
        """Forget a skill (its LOAD gates stopped passing); a no-op when unknown."""
        ...


TaskStatus = Literal["working", "input_required", "completed", "cancelled", "failed"]
TERMINAL_TASK_STATUSES = frozenset({"completed", "cancelled", "failed"})


@dataclass(frozen=True)
class McpTask:
    """A durable MCP task (SEP-2663) holding one gated call until an out-of-band decision
    (SEP-2848). The record IS the call binding: tool, FULL arguments, the originating
    authorization context (session + owner) and the approvals it waits on. It is never a grant:
    on a decision the call is re-evaluated, then claimed exactly once, then run."""

    task_id: str
    session_id: str
    owner: str  # Principal.subject of the session owner that made the call
    kind: Literal["tool", "load"]  # a gated tool call, or a pending load_skill
    name: str  # full tool name (kind "tool") or skill name (kind "load")
    server: str | None  # gateway server (kind "tool")
    tool: str | None  # bare tool name on `server` (kind "tool")
    args: Mapping[str, Any] = field(repr=False, default_factory=dict)  # full call args
    approval_ids: tuple[str, ...] = ()
    request_id: str = ""
    status: TaskStatus = "working"
    status_message: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    ttl_ms: int | None = None
    poll_interval_ms: int = 5000
    claim_token: str | None = None  # set once, atomically: the execution claim
    claimed_at: float | None = None
    result: Mapping[str, Any] | None = field(repr=False, default=None)  # CallToolResult (dict)
    error: Mapping[str, Any] | None = None  # JSON-RPC error object (status "failed")
    disposition: str | None = None  # io.modelcontextprotocol/tool-approval-disposition

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_TASK_STATUSES

    @property
    def pending(self) -> bool:
        """Not terminal and not yet claimed: the call has not started and nothing ran."""
        return not self.terminal and self.claim_token is None


@runtime_checkable
class TaskStore(Protocol):
    """Durable task records. Transitions are compare-and-set: of a claim, a denial, a
    cancellation and an expiry racing for one pending task exactly one wins."""

    async def create(self, task: McpTask) -> McpTask:
        """Durable before it returns (the caller then hands the task id to the client)."""
        ...

    async def get(self, task_id: str) -> McpTask | None: ...

    async def for_approval(self, approval_id: str) -> Sequence[McpTask]:
        """Open (non-terminal) tasks waiting on this approval."""
        ...

    async def list_open(self, limit: int = 100) -> Sequence[McpTask]: ...

    async def claim(self, task_id: str, token: str, *, at: float) -> McpTask | None:
        """Pending -> claimed, once. None when the task is no longer pending (someone else
        claimed it, or it ended)."""
        ...

    async def finish(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        at: float,
        claim_token: str | None = None,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
        disposition: str | None = None,
        message: str | None = None,
    ) -> McpTask | None:
        """-> terminal. With `claim_token` only the claim holder may finish a claimed task;
        without it only an unclaimed (pending) task can end. None when the guard fails."""
        ...

    async def set_message(self, task_id: str, message: str | None, *, at: float) -> None: ...


# ---------------------------------------------------------------------------
# Plan + events: what the runtime hands a harness adapter, and what comes back
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """Result of preflight (preconditions + route + route-stage gates)."""

    request: RequestContext
    halted: bool
    halt_reasons: tuple[str, ...]
    visible_skills: tuple[SkillManifest, ...]  # materialized for the harness
    hidden_skills: Mapping[str, str]  # skill -> reason (denied/pending at ROUTE stage)
    route: RouteResult | None
    decisions: tuple[Decision, ...]
    context_notes: tuple[str, ...] = ()  # injected into the model's context (e.g. why hidden)


EventType = Literal[
    "user_prompt",  # first event of every turn: {prompt, principal: subject, continuation: bool}
    "plan",  # preflight finished (payload: Plan summary)
    "text",  # assistant text delta or block
    "tool_use",
    "tool_result",
    "gate",  # a Decision was made (any stage)
    "skill_loaded",
    "approval_requested",
    "approval_decided",  # emitted onto the owning session's stream when an approver decides
    "approval_extended",  # an approver extended a pending approval's decision deadline
    "halted",
    "error",
    "done",
]


@dataclass(frozen=True)
class HollowEvent:
    """Harness-agnostic event stream consumed by the REPL, the SSE endpoint, and workflows."""

    type: EventType
    session_id: str
    request_id: str
    data: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class HarnessAdapter(Protocol):
    """Runs one request for one session against a Plan, enforcing gates at LOAD time and
    the capability ledger on every tool call. Implementations: claude_sdk (first)."""

    name: str

    def run(self, plan: Plan, workspace: Path) -> AsyncIterator[HollowEvent]: ...


# ---------------------------------------------------------------------------
# Durable session state + resumable invocation (phase 3a)
#
# Hosting model: a platform (AgentCore, Lyzr, ...) runs the agent runtime and resumes a
# session when a REST request arrives carrying the same session id, within some window. The
# runtime must therefore work warm (in-memory state intact) AND cold (fresh process): all
# state below lives behind these interfaces (memory impls for tests/REPL, Postgres for real).
# The session id is the PLATFORM's id and is canonical everywhere.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionRecord:
    id: str  # platform-supplied, canonical
    owner: Principal
    title: str
    created_at: float
    policy: Policy = field(default_factory=Policy)
    harness: Mapping[str, Any] = field(default_factory=dict)  # e.g. {"claude_sdk_session": "..."}


@dataclass(frozen=True)
class StoredEvent:
    """A HollowEvent once persisted: per-session monotonically increasing `seq`."""

    seq: int
    ts: float
    event: HollowEvent


@runtime_checkable
class SessionStore(Protocol):
    async def create(self, record: SessionRecord) -> SessionRecord: ...  # idempotent on id

    async def get(self, session_id: str) -> SessionRecord | None: ...

    async def list_for_owner(self, subject: str) -> Sequence[SessionRecord]: ...

    async def set_harness(self, session_id: str, key: str, value: Any) -> None: ...

    async def claim_request(self, session_id: str, request_id: str) -> bool:
        """Idempotency: True the first time a request id is seen for the session."""
        ...


@runtime_checkable
class EventLog(Protocol):
    async def append(self, event: HollowEvent) -> StoredEvent: ...

    async def since(
        self, session_id: str, after_seq: int = 0, limit: int | None = None
    ) -> Sequence[StoredEvent]: ...

    def tail(self, session_id: str, after_seq: int = 0) -> AsyncIterator[StoredEvent]:
        """Replay after `after_seq`, then follow live appends (from any process)."""
        ...


@runtime_checkable
class TranscriptStore(Protocol):
    """Opaque, harness-owned conversation transcripts (e.g. Claude SDK JSONL entries), so a
    cold runtime can resume the model conversation. `key` is harness-defined."""

    async def append(
        self, session_id: str, key: str, entries: Sequence[Mapping[str, Any]]
    ) -> None: ...

    async def load(self, session_id: str, key: str) -> Sequence[Mapping[str, Any]] | None: ...


@runtime_checkable
class SessionLease(Protocol):
    """At most one running turn per session across all processes."""

    async def acquire(self, session_id: str, holder: str, ttl_s: float) -> bool: ...

    async def release(self, session_id: str, holder: str) -> None: ...


@dataclass(frozen=True)
class OutboxMessage:
    id: str
    topic: str  # e.g. "resume"
    key: str  # e.g. session id
    payload: Mapping[str, Any]
    attempts: int = 0


@runtime_checkable
class Outbox(Protocol):
    """Reliable at-least-once delivery (e.g. "tell the platform to resume session X")."""

    async def enqueue(
        self,
        topic: str,
        key: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        not_before: float | None = None,  # epoch seconds; not claimable before this
    ) -> None: ...

    async def claim(self, topic: str, limit: int, lease_s: float) -> Sequence[OutboxMessage]: ...

    async def complete(self, message_id: str) -> None: ...

    async def retry_later(self, message_id: str, error: str, delay_s: float) -> None: ...


class InvokeKind(StrEnum):
    MESSAGE = "message"  # a user prompt
    APPROVAL_DECIDED = "approval_decided"  # control plane: an approval for this session changed
    RESUME = "resume"  # continue whatever is pending (e.g. requester came back)


@dataclass(frozen=True)
class InvokeRequest:
    """The one entry into an agent runtime. Same shape in-process and over REST."""

    kind: InvokeKind
    session_id: str
    request_id: str  # idempotency key; platforms retry
    principal: Principal  # who this turn acts as (always the session owner for continuations)
    prompt: str | None = None
    policy: Policy | None = None
    approval_id: str | None = None
    # Fresh user access token if the user is present; None when resumed by an approver's
    # action. Tools in `user` identity mode must wait when this is None.
    user_token: str | None = None


@runtime_checkable
class RuntimeClient(Protocol):
    """How the control plane reaches a runtime: in-process (dev) or the platform's REST API.
    Returns once accepted; events flow through the shared EventLog."""

    async def invoke(self, request: InvokeRequest) -> None: ...


# ---------------------------------------------------------------------------
# Phase 3: MCP gateway, identity modes, audit (see docs/phase3-gateway-identity.md)
#
# Harnesses never talk to real MCP servers. Each downstream server declared in hollow.yaml is
# exposed to the harness THROUGH hollow's gateway (same server name, so tool names stay
# `mcp__<server>__<tool>` and skills reference them in `allowed-tools`). Per call the gateway
# re-checks the session's ledger, obtains a credential for the server's identity mode from a
# CredentialBroker, forwards the call, and writes an AuditRecord.
# ---------------------------------------------------------------------------


class IdentityMode(StrEnum):
    USER = "user"  # OBO token exchange (RFC 8693): downstream sees the USER
    AGENT_FOR_USER = "agent_for_user"  # delegation: sub=user, act=agent (or signed attestation)
    AGENT = "agent"  # client credentials: downstream sees the AGENT; who-for lives in audit
    USER_CONNECTED = "user_connected"  # third-party account linked via PKCE (deferred)


@dataclass(frozen=True)
class McpServerSpec:
    """Operator-controlled (hollow.yaml `mcp_servers`). Skills only reference `name`."""

    name: str  # harness-visible server name; tools appear as mcp__<name>__<tool>
    url: str  # downstream streamable-HTTP MCP endpoint
    identity: IdentityMode = IdentityMode.AGENT
    audience: str | None = None  # token-exchange audience / resource for this server
    scopes: tuple[str, ...] = ()
    tool_identity: Mapping[str, IdentityMode] = field(default_factory=dict)  # per-tool override
    description: str = ""
    # Operator tool gates (docs/wave4.md §3): tool name (glob) -> gate names. Always enforced,
    # in addition to any a loaded skill declares via META_TOOL_REQUIRES.
    tool_gates: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Operator-declared argument fields approvers see verbatim: tool name (glob) -> top-level
    # argument names. Everything else about the call stays hidden from approvers.
    approver_fields: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Operator AuthZEN mappings (hollow.policy): tool name (glob) -> the validated config entry.
    authzen_mappings: Mapping[str, Any] = field(default_factory=dict)

    def identity_for(self, tool: str) -> IdentityMode:
        return self.tool_identity.get(tool, self.identity)


@dataclass(frozen=True)
class Credential:
    """What the gateway presents downstream. Never logged; only `jti` reaches the audit log."""

    token: str
    mode: IdentityMode
    subject: str  # who the downstream will see as `sub`
    actor: str | None = None  # the agent identity when acting for someone (act.sub)
    audience: str | None = None
    expires_at: float | None = None
    jti: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)  # e.g. an actor attestation


class CredentialUnavailable(Exception):
    """The broker can't produce a credential right now. `problem` explains why (RFC 9457);
    `wait_for_user` means a fresh user login will fix it (e.g. resumed by an approver with
    user_token=None in USER mode) and the session should hold rather than fail."""

    def __init__(self, problem: Problem, *, wait_for_user: bool = False):
        super().__init__(problem.detail or problem.title or "credential unavailable")
        self.problem = problem
        self.wait_for_user = wait_for_user


@runtime_checkable
class CredentialBroker(Protocol):
    async def credential_for(
        self, *, server: McpServerSpec, tool: str, request: RequestContext
    ) -> Credential:
        """Raise CredentialUnavailable when no credential can be issued."""
        ...


@dataclass(frozen=True)
class AuditRecord:
    """One gateway tool call. Arguments are NOT stored (PII); only a digest."""

    id: str
    ts: float
    session_id: str
    request_id: str
    server: str
    tool: str
    skill: str | None  # skill that unlocked the tool (from the ledger)
    requester: str  # Principal.subject of the session owner / turn principal
    acting_as: str | None  # subject the downstream saw (Credential.subject)
    actor: str | None  # agent identity when delegated / agent mode
    identity_mode: IdentityMode | None
    approval_ids: tuple[str, ...] = ()  # approvals that enabled the skill this session
    approvers: tuple[str, ...] = ()  # their decided_by subjects
    token_jti: str | None = None
    outcome: Literal["allowed", "denied", "pending", "error"] = "allowed"
    problem: Mapping[str, Any] | None = None  # RFC 9457 dict when denied/error
    args_digest: str | None = None  # sha256 of canonical JSON args
    duration_ms: float | None = None


@runtime_checkable
class AuditLog(Protocol):
    async def append(self, record: AuditRecord) -> None: ...

    async def query(
        self,
        *,
        session_id: str | None = None,
        requester: str | None = None,
        since: float | None = None,
        limit: int = 100,
    ) -> Sequence[AuditRecord]: ...


# ---------------------------------------------------------------------------
# Approvals v2: standing approvals + summarizer (docs/approvals-v2.md)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StandingApproval:
    """'Approve all requests from <requester> for <gate> [and <skill>] between starts/ends.'
    Created by someone who satisfies the gate's ApproverPolicy. Matching ASK requests are
    created already GRANTED with via_standing=<id> (still real Approval rows for audit)."""

    id: str
    requester: str  # Principal.subject the standing approval covers
    gate: str
    skill: str | None  # None = any skill requiring this gate
    created_by: str
    starts_at: float
    ends_at: float
    note: str | None = None
    revoked_at: float | None = None
    revoked_by: str | None = None

    def active(self, now: float) -> bool:
        return self.revoked_at is None and self.starts_at <= now < self.ends_at


@runtime_checkable
class StandingApprovalStore(Protocol):
    async def create(self, standing: StandingApproval) -> StandingApproval: ...

    async def get(self, standing_id: str) -> StandingApproval | None: ...

    async def find_active(
        self, *, requester: str, gate: str, skill: str | None, now: float
    ) -> StandingApproval | None:
        """Most specific match first (skill-scoped before gate-wide)."""
        ...

    async def list(
        self, *, created_by: str | None = None, active_at: float | None = None
    ) -> Sequence[StandingApproval]: ...

    async def revoke(self, standing_id: str, *, by: str, at: float) -> StandingApproval: ...


@runtime_checkable
class Summarizer(Protocol):
    """Writes the 1-2 sentence description approvers see INSTEAD of the raw prompt. Must not
    quote the prompt or include personal data, credentials or content details."""

    async def summarize(
        self,
        *,
        prompt: str,
        skill: str | None,
        gate: str,
        reason: str,
        tool: str | None = None,
        tool_args: Mapping[str, Any] | None = None,
    ) -> str:
        """`tool`/`tool_args` are passed only for TOOL-stage approvals: describe the intended
        call under the same rules (no quoting, no PII, no values from the arguments)."""
        ...


# ---------------------------------------------------------------------------
# Notifications (wave 4, docs/wave4.md §1): durable, per-recipient, pushed live
# ---------------------------------------------------------------------------

NotificationType = Literal["reminder", "waiting_for_user", "skill_update"]


@dataclass(frozen=True)
class Notification:
    id: str
    # A `Principal.subject`, or `role:<name>` for everyone who holds that (expanded) role; a
    # notification is only ever shown to principals whose recipient set contains it.
    recipient: str
    type: NotificationType
    data: Mapping[str, Any]  # never raw prompts or tool args
    created_at: float
    dedupe_key: str | None = None  # unique when set: re-delivery is a no-op
    read_at: float | None = None  # as seen by the viewer it was listed for (per-viewer state)
    resolved_at: float | None = None  # the thing it was about is settled (decided, expired...)
    session_id: str | None = None
    approval_id: str | None = None


@runtime_checkable
class NotificationStore(Protocol):
    async def add(self, n: Notification) -> Notification | None:
        """Insert; returns None (and changes nothing) if `dedupe_key` already exists."""
        ...

    async def deliver_due_reminders(self, now: float, approvals: ApprovalStore) -> int:
        """Atomically turn each due approval reminder into a `reminder` notification for the
        approver who set it (dedupe key `reminder:<approval>:<approver>:<remind_at>`), skipping
        approvals no longer REQUESTED. Safe to run from any process, concurrently."""
        ...

    async def list(
        self,
        viewer: str,
        recipients: Collection[str],
        *,
        unread_only: bool = False,
        include_resolved: bool = False,
    ) -> Sequence[Notification]:
        """Notifications addressed to any of `recipients` (the viewer's recipient set: their
        subject plus `role:<r>` for each expanded role), with `read_at` as THIS viewer has it."""
        ...

    async def mark_read(
        self, viewer: str, recipients: Collection[str], ids: Sequence[str] | None, *, at: float
    ) -> int:
        """Marks read FOR `viewer` only (per-viewer state: one admin reading a `role:admin`
        notification does not read it for the others). ids None = all visible to the viewer;
        ids outside `recipients` are not matched. Returns how many were newly read."""
        ...

    async def resolve(
        self,
        *,
        approval_id: str | None = None,
        session_id: str | None = None,
        type: NotificationType | None = None,
        at: float,
    ) -> int: ...

    def subscribe(self, recipients: Collection[str]) -> AsyncIterator[Notification]:
        """Live feed of notifications addressed to any of `recipients` (Postgres: LISTEN/NOTIFY).
        Pushed notifications carry no per-viewer read state (new ones are unread)."""
        ...


# ---------------------------------------------------------------------------
# Remote skill versions (wave 4, docs/wave4.md §2): SEP-2640 skills over MCP
# ---------------------------------------------------------------------------

#: strict (default, SEP-2640): any change to a skill's file set or a file digest revokes its prior
#: approval; the new version is held and the skill is unavailable until a reviewer approves it.
#: First sight needs approval too, so `allowed-tools` is never granted unapproved.
#: The rest are opt-in DEVIATIONS (docs/mcp-skills.md "Deviations"). guarded: text-only updates
#: apply, capability changes are held while the last approved version keeps serving. trusted:
#: updates apply except ones that widen the `allowed-tools` grant. instructions: like guarded,
#: with scripts, `allowed-tools` and MCP servers always stripped (never grants anything).
TrustMode = Literal["strict", "trusted", "guarded", "instructions"]

#: approved: servable. held: awaiting review. rejected: never offered again. revoked: was
#: approved, then a changed version revoked it (strict); it is held again if the remote offers it.
SkillVersionState = Literal["approved", "held", "rejected", "revoked"]


@dataclass(frozen=True)
class CapabilityFingerprint:
    """What a skill version can DO, independent of its prose. Two versions with equal
    fingerprints differ only in text, so a guarded source applies the update automatically."""

    allowed_tools: frozenset[str] = frozenset()
    mcp_servers: frozenset[str] = frozenset()
    requires: frozenset[str] = frozenset()  # gate names
    on_deny: str | None = None
    tool_requires: frozenset[tuple[str, str]] = frozenset()  # (tool, gate)
    scripts: frozenset[tuple[str, str]] = frozenset()  # (path, sha256)


@dataclass(frozen=True)
class SkillVersion:
    source: str
    skill: str
    digest: str  # bundle digest (SkillManifest.digest)
    fingerprint: CapabilityFingerprint
    state: SkillVersionState
    fetched_at: float
    approval_id: str | None = None  # the kind="skill_update" approval for a held version
    decided_by: str | None = None


@runtime_checkable
class SkillVersionStore(Protocol):
    """Content-addressed cache of remote skill bundles + their review state (under `guarded` a
    held update does not take the last approved version offline: "stale-while-review")."""

    async def put_bundle(self, source: str, bundle: SkillBundle) -> None: ...

    async def get_bundle(self, source: str, skill: str, digest: str) -> SkillBundle | None: ...

    async def record(self, version: SkillVersion) -> SkillVersion: ...

    async def get(self, source: str, skill: str, digest: str) -> SkillVersion | None: ...

    async def current_approved(self, source: str, skill: str) -> SkillVersion | None: ...

    async def set_state(
        self,
        source: str,
        skill: str,
        digest: str,
        state: SkillVersionState,
        *,
        decided_by: str | None = None,
    ) -> SkillVersion: ...

    async def list_versions(self, source: str, skill: str | None = None) -> Sequence[SkillVersion]:
        """Every version recorded for the source (optionally one skill), oldest first."""
        ...
