"""Core contracts for hollow.

This module is the *shared contract* between every part of the system (core, routers,
harness adapters, web service, workflows). It must stay free of any harness or model
provider import. Change it deliberately: everything else is built against it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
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
    """Per-request policy supplied by the caller (CLI flags, API body, token claims)."""

    allow_skills: tuple[str, ...] = ("*",)  # fnmatch globs; deny wins
    deny_skills: tuple[str, ...] = ()
    attributes: Mapping[str, Any] = field(default_factory=dict)  # free-form, readable by gates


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


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


class Stage(StrEnum):
    PRECONDITION = "precondition"  # before any model/router call
    ROUTE = "route"  # after the router predicts skills, before the main model runs
    LOAD = "load"  # the harness is trying to load a skill (Skill tool call)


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

    @classmethod
    def allow(cls) -> GateResult:
        return cls(Verdict.ALLOW)

    @classmethod
    def deny(cls, reason: str) -> GateResult:
        return cls(Verdict.DENY, reason)

    @classmethod
    def pending(cls, reason: str, approval_id: str) -> GateResult:
        return cls(Verdict.PENDING, reason, approval_id)


@dataclass(frozen=True)
class GateContext:
    stage: Stage
    request: RequestContext
    skill: SkillManifest | None  # None for global preconditions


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


@dataclass(frozen=True)
class GateOutcome:
    """One gate's evaluation."""

    gate: str
    result: GateResult
    on_deny: OnDeny  # effective mode (skill override applied)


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


# ---------------------------------------------------------------------------
# Approvals (long-running gates). In-memory now; Temporal-backed in phase 3.
# ---------------------------------------------------------------------------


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
    ) -> Approval: ...

    async def get(self, approval_id: str) -> Approval | None: ...

    async def find(self, *, session_id: str, skill: str | None, gate: str) -> Approval | None: ...

    async def decide(
        self, approval_id: str, *, granted: bool, decided_by: str, note: str | None = None
    ) -> Approval:
        """Raw state change, no authorization. Callers go through hollow.core.rbac.decide()."""
        ...

    async def list_pending(self) -> Sequence[Approval]:
        """All REQUESTED approvals across sessions (for approver inboxes)."""
        ...

    async def expire_due(self, now: float) -> Sequence[Approval]:
        """Sweeper: mark REQUESTED approvals with expires_at <= now as EXPIRED; return them."""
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
        self, topic: str, key: str, payload: Mapping[str, Any], *, dedupe_key: str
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
