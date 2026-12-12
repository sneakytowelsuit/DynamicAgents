"""Control plane: sessions, turns, approvals over the stores (SessionStore, EventLog,
ApprovalStore, Outbox) and a RuntimeClient. It never runs a turn itself.

* messages -> `InvokeRequest(MESSAGE, user_token=<caller's bearer>)` via the RuntimeClient;
* approval decisions -> decide + `resume` outbox message (atomically when the stores can), then
  `OutboxWorker` delivers `InvokeRequest(APPROVAL_DECIDED, principal=session owner,
  user_token=None)` with backoff;
* `sweep_expired` marks lapsed approvals EXPIRED and tells the session's stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from hollow.core import rbac
from hollow.core.approvals import rerequest_status
from hollow.core.config import ApprovalsConfig
from hollow.core.types import (
    SKILL_UPDATE_SESSION_PREFIX,
    Approval,
    ApprovalState,
    ApproverPolicy,
    HollowEvent,
    InvokeKind,
    InvokeRequest,
    Notification,
    Policy,
    Principal,
    RuntimeClient,
    SessionRecord,
    StandingApproval,
    StoredEvent,
    Summarizer,
)
from hollow.host.errors import Busy
from hollow.host.stores import RESUME_TOPIC, Stores, decide_and_enqueue
from hollow.summarize import TemplateSummarizer, template_summary

log = logging.getLogger(__name__)
MAX_SUMMARY = 500
MAX_JUSTIFICATION = 1000
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class SessionBusy(Conflict):
    """A turn is already running in the session (retryable)."""


class InvalidId(ValueError):
    pass


class Invalid(ValueError):
    """A request value is wrong (422). `field` names the body member."""

    def __init__(self, msg: str, field: str = "body"):
        super().__init__(msg)
        self.field = field


class RerequestLimited(Conflict):
    """Cooldown or cap reached for a re-request (409 rerequest-limited)."""

    def __init__(self, msg: str, retry_after_s: int | None):
        super().__init__(msg)
        self.retry_after_s = retry_after_s


def parse_time(value: Any, what: str = "time") -> float:
    """Epoch seconds (number or numeric string) or ISO 8601 (naive = UTC) -> epoch seconds."""
    if isinstance(value, bool):
        raise Invalid(f"{what} must be an ISO 8601 time or epoch seconds", what)
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        v = value.strip()
        try:
            return float(v)
        except ValueError:
            pass
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise Invalid(f"{what} must be an ISO 8601 time or epoch seconds", what) from None
        return (d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp()
    raise Invalid(f"{what} must be an ISO 8601 time or epoch seconds", what)


def envelope(s: StoredEvent) -> dict[str, Any]:
    e = s.event
    return {
        "type": e.type,
        "session_id": e.session_id,
        "request_id": e.request_id,
        "seq": s.seq,
        "ts": s.ts,
        "data": dict(e.data),
    }


def approval_json(a: Approval) -> dict[str, Any]:
    return {
        "id": a.id,
        "session_id": a.session_id,
        "skill": a.skill,
        "gate": a.gate,
        "kind": a.kind,
        # TOOL-stage approvals: which tool and what a grant covers. `call_details` are the
        # operator-declared argument fields, verbatim; no other argument and not the args
        # digest is exposed.
        "tool": a.tool,
        "call_details": dict(a.call_details) if a.call_details else None,
        "scope": (("call" if a.args_digest else "tool") if a.tool else None),
        "reason": a.reason,
        "requested_by": a.requested_by,
        "approvers": {
            "roles": sorted(a.approvers.roles),
            "min_level": a.approvers.min_level,
            "allow_self": a.approvers.allow_self,
        },
        "state": a.state.value,
        "decided_by": a.decided_by,
        "note": a.note,
        "expires_at": a.expires_at,
        "created_at": a.created_at,
        "decision_deadline": a.decision_deadline,
        "effective_at": a.effective_at,
        "supersedes": a.supersedes,
        "justification": a.justification,
        "via_standing": a.via_standing,
        "summary": a.summary,
        "summary_source": a.summary_source,
        "shared": a.shared,
        "skill_digest": a.skill_digest,
        # skill_update reviews belong to a skill source, not a session (docs/wave4.md section 2)
        "source": a.session_id.removeprefix(SKILL_UPDATE_SESSION_PREFIX)
        if a.kind == "skill_update"
        else None,
    }


def tool_continuation(a: Approval, name: str) -> str:
    """The resume prompt for a TOOL-stage approval: retry that tool call."""
    if a.state is ApprovalState.GRANTED:
        if a.args_digest:  # scope "call"
            return (
                f"Approval to run tool {a.tool} was granted by {name}. Retry that exact tool call "
                "now, with exactly the same arguments as before (a grant covers those arguments "
                "only, and once), then continue the original request."
            )
        return (
            f"Approval to use tool {a.tool} was granted by {name}. Retry that tool call now, "
            "then continue the original request."
        )
    note = f" ({a.note})" if a.note else ""
    return (
        f"Approval to run tool {a.tool} was {a.state.value} by {name}{note}. Do not retry it; "
        "tell the user and continue without it."
    )


def public(r: SessionRecord) -> dict[str, Any]:
    return {"id": r.id, "title": r.title, "owner": r.owner.subject, "created_at": r.created_at}


def is_running(events: list[StoredEvent]) -> bool:
    """A turn is running while the latest user_prompt has no `done` after it."""
    for s in reversed(events):
        if s.event.type == "done":
            return False
        if s.event.type == "user_prompt":
            return True
    return False


class ControlPlane:
    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        hierarchy: rbac.RoleHierarchy,
        *,
        auto_resume_on_grant: bool = True,
        approvals_config: ApprovalsConfig | None = None,
        approval_ttl_s: float = 7 * 24 * 3600.0,
        summarizer: Summarizer | None = None,
        default_approvers: ApproverPolicy | None = None,
        gate_approvers: Callable[[str], ApproverPolicy | None] | None = None,
        review_sources: Sequence[str] = (),
    ):
        self.stores = stores
        self.client = client
        self.hierarchy = hierarchy
        self.auto_resume = auto_resume_on_grant
        self.cfg = approvals_config or ApprovalsConfig()
        self.approval_ttl_s = approval_ttl_s
        self.summarizer: Summarizer = summarizer or TemplateSummarizer()
        self._default_approvers = default_approvers or ApproverPolicy(min_level="admin")
        self._gate_approvers = gate_approvers
        # Names of the remote skill sources whose `skill_update` reviews the inbox history shows.
        self.review_sources = tuple(review_sources)
        # Called with the approval id after every decision (an in-process gateway advances the MCP
        # tasks waiting on it). A separate gateway process polls / sweeps instead.
        self.task_hook: Callable[[str], Awaitable[None]] | None = None
        self.task_sweep: Callable[[], Awaitable[None]] | None = None
        self.known: dict[str, Principal] = {}
        self._sum_locks: dict[str, asyncio.Lock] = {}
        # Set by the app lifespan (hollow.orchestration): told about approval lifecycle changes.
        self.orchestrator: Any = None

    def policy_for_gate(self, gate: str) -> ApproverPolicy | None:
        """Who may approve `gate` (None: no such gate). Without a gate registry, any name is
        checked against the default approver policy."""
        if self._gate_approvers is None:
            return self._default_approvers
        return self._gate_approvers(gate)

    # -- sessions ------------------------------------------------------------------------

    async def create(
        self, principal: Principal, title: str | None, session_id: str | None = None
    ) -> SessionRecord:
        if session_id is not None and not SESSION_ID.fullmatch(session_id):
            raise InvalidId("session id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}")
        sid = session_id or uuid.uuid4().hex[:12]
        rec = await self.stores.sessions.create(
            SessionRecord(sid, principal, title or "New session", time.time())
        )
        if rec.owner.subject != principal.subject:
            raise Conflict(f"session {sid} already exists")
        return rec

    async def list_owned(self, principal: Principal) -> list[SessionRecord]:
        recs = await self.stores.sessions.list_for_owner(principal.subject)
        return sorted(recs, key=lambda r: -r.created_at)

    async def get_owned(self, session_id: str, principal: Principal) -> SessionRecord:
        """404 (not 403) for other people's sessions, so ids don't leak."""
        r = await self.stores.sessions.get(session_id)
        if r is None or r.owner.subject != principal.subject:
            raise NotFound(session_id)
        return r

    async def history(self, session_id: str) -> tuple[list[dict[str, Any]], bool]:
        evs = list(await self.stores.events.since(session_id, 0))
        return [envelope(s) for s in evs], is_running(evs)

    # -- turns ---------------------------------------------------------------------------

    async def start_turn(
        self,
        record: SessionRecord,
        principal: Principal,
        prompt: str,
        policy: Policy | None,
        user_token: str | None,
    ) -> str:
        rid = uuid.uuid4().hex[:8]
        req = InvokeRequest(
            InvokeKind.MESSAGE,
            record.id,
            rid,
            principal,
            prompt=prompt,
            policy=policy,
            user_token=user_token,
        )
        try:
            await self.client.invoke(req)
        except Busy as e:
            raise SessionBusy("a turn is already running in this session") from e
        return rid

    # -- approvals -----------------------------------------------------------------------
    #
    # Privacy (docs/approvals-v2.md section 4): approvers never see the prompt. They get the
    # summary the requester released, plus requester name, skill, gate, reason, justification,
    # deadline and the re-request chain. The prompt itself is read from the owner-only event
    # log and only ever goes to the Summarizer.

    def remember(self, principal: Principal) -> None:
        """Record who has authenticated, so standing approvals can name users (username, name,
        email or subject)."""
        self.known[principal.subject] = principal

    def _released(self, a: Approval) -> bool:
        """Approvers see an approval only once it has a summary AND the requester released it."""
        return a.shared and a.summary is not None

    async def _tool_args_for(self, a: Approval) -> Mapping[str, Any] | None:
        """The raw arguments of the tool call behind a TOOL-stage approval (or its
        predecessor's), from the `approval_requested` event in the owner-only event log. Like
        the prompt: only ever handed to the summarizer, never returned by any endpoint."""
        cur: Approval | None = a
        for _ in range(20):
            if cur is None or cur.tool is None:
                return None
            evs = await self.stores.events.since(cur.session_id, 0)
            for s in evs:
                e = s.event
                if e.type == "approval_requested" and e.data.get("approval_id") == cur.id:
                    args = e.data.get("tool_args")
                    if isinstance(args, Mapping):
                        return args
            cur = await self.stores.approvals.get(cur.supersedes) if cur.supersedes else None
        return None

    async def _prompt_for(self, a: Approval) -> str:
        """The prompt of the turn that raised the approval (or its predecessor's). Only ever
        handed to the summarizer, never returned by any endpoint."""
        cur: Approval | None = a
        for _ in range(20):
            if cur is None:
                break
            evs = await self.stores.events.since(cur.session_id, 0)
            rid = next(
                (
                    s.event.request_id
                    for s in evs
                    if s.event.type == "approval_requested"
                    and s.event.data.get("approval_id") == cur.id
                ),
                None,
            )
            prompt = next(
                (
                    str(s.event.data.get("prompt", ""))
                    for s in evs
                    if s.event.type == "user_prompt" and s.event.request_id == rid
                ),
                "",
            )
            if prompt:
                return prompt
            cur = await self.stores.approvals.get(cur.supersedes) if cur.supersedes else None
        return ""

    async def ensure_summaries(self) -> None:
        """Generate the summary for every open approval that lacks one. The runtime creates
        approvals without calling the summarizer; this runs on reads and from the app's
        background loop (and `on_approval_created` for anyone who wants it sooner)."""
        pending = [a for a in await self.stores.approvals.list_pending() if a.summary is None]
        if pending:
            await asyncio.gather(*(self._summarize(a) for a in pending))

    async def _hook(self, name: str, *args: Any) -> None:
        """Best-effort notification to the orchestrator; the DB write already happened."""
        if self.orchestrator is None:
            return
        try:
            await getattr(self.orchestrator, name)(*args)
        except Exception:
            log.warning("orchestrator hook %s failed", name, exc_info=True)

    async def on_approval_created(self, approval_id: str) -> None:
        a = await self.stores.approvals.get(approval_id)
        if a is not None:
            await self._hook("on_approval_created", a)
        if a is not None and a.state is ApprovalState.REQUESTED and a.summary is None:
            await self._summarize(a)

    async def _summarize(self, a: Approval) -> None:
        lock = self._sum_locks.setdefault(a.id, asyncio.Lock())
        async with lock:
            cur = await self.stores.approvals.get(a.id)
            if cur is None or cur.state is not ApprovalState.REQUESTED or cur.summary is not None:
                return
            fallback = template_summary(
                skill=cur.skill, gate=cur.gate, reason=cur.reason, tool=cur.tool
            )
            try:
                extra: dict[str, Any] = {}
                if cur.tool is not None:  # old summarizers never see these keywords
                    extra = {"tool": cur.tool, "tool_args": await self._tool_args_for(cur)}
                text = await self.summarizer.summarize(
                    prompt=await self._prompt_for(cur),
                    skill=cur.skill,
                    gate=cur.gate,
                    reason=cur.reason,
                    **extra,
                )
            except Exception:
                log.exception("summarizer failed for approval %s", a.id)
                text = fallback
            text = (text or fallback).strip()[:MAX_SUMMARY]
            try:
                await self.stores.approvals.update_summary(
                    a.id,
                    summary=text,
                    source="template" if text == fallback else "model",
                    shared=self.cfg.summary_review == "optional",
                )
            except ValueError:  # decided in the meantime
                pass
        self._sum_locks.pop(a.id, None)

    async def _history(self, a: Approval) -> list[Approval]:
        items = await self.stores.approvals.list_for_session(a.session_id)
        return [
            x
            for x in items
            if (x.skill, x.gate, x.tool, x.args_digest) == (a.skill, a.gate, a.tool, a.args_digest)
        ]

    async def _chain(self, a: Approval) -> list[dict[str, Any]]:
        """Earlier approvals this one follows (oldest first)."""
        out: list[dict[str, Any]] = []
        cur = a
        for _ in range(20):
            if not cur.supersedes:
                break
            prev = await self.stores.approvals.get(cur.supersedes)
            if prev is None:
                break
            out.insert(
                0,
                {
                    "id": prev.id,
                    "state": prev.state.value,
                    "decided_by": prev.decided_by,
                    "note": prev.note,
                    "justification": prev.justification,
                    "created_at": prev.created_at,
                },
            )
            cur = prev
        return out

    async def _rerequest_info(self, a: Approval) -> dict[str, Any]:
        hist = await self._history(a)
        cfg = self.cfg
        used = sum(1 for x in hist if x.supersedes is not None)
        info: dict[str, Any] = {
            "can": False,
            "after": None,
            "reason": None,
            "cooldown_s": cfg.rerequest_cooldown_s,
            "max": cfg.max_rerequests,
            "used": used,
        }
        if not hist or hist[-1].id != a.id:
            info["reason"] = "this approval was already requested again" if hist else "unknown"
            return info
        can, after, why = rerequest_status(
            hist,
            now=time.time(),
            cooldown_s=cfg.rerequest_cooldown_s,
            max_rerequests=cfg.max_rerequests,
        )
        info.update(can=can, after=after, reason=None if can else why)
        return info

    async def _view(self, a: Approval, principal: Principal) -> dict[str, Any]:
        now = time.time()
        mine = a.requested_by == principal.subject
        ok, why = rbac.can_approve(principal, a, self.hierarchy)
        if a.state is not ApprovalState.REQUESTED:
            ok, why = False, f"already {a.state.value}"
        elif not mine and not self._released(a):
            ok, why = False, "the requester has not sent this to approvers yet"
        s = None if a.kind == "skill_update" else await self.stores.sessions.get(a.session_id)
        out: dict[str, Any] = {
            **approval_json(a),
            "requested_by_name": s.owner.name if s else None,
            "can_decide": ok,
            "why": why,
            "chain": await self._chain(a),
            "released": self._released(a),
            "scheduled": a.state is ApprovalState.GRANTED
            and a.effective_at is not None
            and a.effective_at > now,
        }
        if a.kind == "skill_update":
            out["from_digest"] = await self._baseline_digest(a)
        if mine:
            out["session_title"] = s.title if s else None
            out["summary_editable"] = a.state is ApprovalState.REQUESTED
            out["needs_review"] = a.state is ApprovalState.REQUESTED and not a.shared
            out["rerequest"] = (
                await self._rerequest_info(a)
                if a.state in (ApprovalState.REJECTED, ApprovalState.EXPIRED)
                else None
            )
        else:
            rem = await self._reminders_of(principal.subject)
            out["my_reminder_at"] = rem.get(a.id)
        return out

    async def _baseline_digest(self, a: Approval) -> str | None:
        """The approved version a skill_update review would replace (what is served meanwhile)."""
        if a.state is not ApprovalState.REQUESTED or a.skill is None:
            return None
        cur = await self.stores.skill_versions.current_approved(
            a.session_id.removeprefix(SKILL_UPDATE_SESSION_PREFIX), a.skill
        )
        return cur.digest if cur and cur.digest != a.skill_digest else None

    async def _reminders_of(self, subject: str) -> dict[str, float]:
        fn = getattr(self.stores.approvals, "list_reminders", None)
        return await fn(subject) if fn is not None else {}

    async def session_approvals(self, record: SessionRecord, principal: Principal):
        await self.ensure_summaries()
        items = await self.stores.approvals.list_for_session(record.id)
        return [await self._view(a, principal) for a in items]

    async def inbox(self, principal: Principal, state: str = "requested") -> list[dict[str, Any]]:
        await self.ensure_summaries()
        if state == "requested":
            items: list[Approval] = list(await self.stores.approvals.list_pending())
        else:
            items = [
                a
                for r in await self.stores.sessions.list_for_owner(principal.subject)
                for a in await self.stores.approvals.list_for_session(r.id)
                if state == "all" or a.state.value == state
            ]
            # Reviews belong to a skill source, not a session owner: show the decided ones to
            # whoever the reviewers policy lets decide (the inbox filter below keeps `mine`).
            for src in self.review_sources:
                for a in await self.stores.approvals.list_for_session(
                    f"{SKILL_UPDATE_SESSION_PREFIX}{src}"
                ):
                    if (state == "all" or a.state.value == state) and rbac.can_approve(
                        principal, a, self.hierarchy
                    )[0]:
                        items.append(a)
        out = []
        for a in items:
            mine = a.requested_by == principal.subject
            if not mine and a.state is ApprovalState.REQUESTED and not self._released(a):
                continue  # unreviewed summaries never reach approvers
            v = await self._view(a, principal)
            if (
                v["can_decide"]
                or mine
                or (a.kind == "skill_update" and a.state is not ApprovalState.REQUESTED)
            ):
                out.append(v)
        return out

    async def _get_visible(self, principal: Principal, approval_id: str) -> Approval:
        """The approval, or NotFound if it does not exist or is not (yet) visible to the caller."""
        a = await self.stores.approvals.get(approval_id)
        if a is None:
            raise NotFound(approval_id)
        if (
            a.state is ApprovalState.REQUESTED
            and a.requested_by != principal.subject
            and not self._released(a)
        ):
            raise NotFound(approval_id)
        return a

    def _parse_future(self, value: Any, what: str, now: float) -> float:
        t = parse_time(value, what)
        if t <= now:
            raise Invalid(f"{what} must be in the future", what)
        return t

    async def decide(
        self,
        principal: Principal,
        approval_id: str,
        granted: bool,
        note: str | None,
        *,
        effective_at: Any = None,
        valid_for_s: float | None = None,
        auto_approve_s: float | None = None,
    ) -> dict[str, Any]:
        """Raises NotFound, rbac.ApprovalForbidden, Conflict, Invalid."""
        now = time.time()
        a = await self._get_visible(principal, approval_id)
        review = a.kind == "skill_update"
        if review and (effective_at not in (None, "") or valid_for_s is not None or auto_approve_s):
            raise Invalid("a skill update review is decided as granted or rejected, nothing else")
        eff: float | None = None
        expires: float | None = None
        if granted and not review:
            if effective_at not in (None, ""):
                eff = self._parse_future(effective_at, "effective_at", now)
                if eff > now + self.approval_ttl_s:
                    raise Invalid("effective_at is too far in the future", "effective_at")
            ttl = self.approval_ttl_s
            if valid_for_s is not None:
                if valid_for_s <= 0 or valid_for_s > self.approval_ttl_s:
                    raise Invalid(
                        f"valid_for_s must be between 1 and {int(self.approval_ttl_s)}",
                        "valid_for_s",
                    )
                ttl = valid_for_s
            expires = (eff or now) + ttl  # validity starts when the grant takes effect
        if auto_approve_s is not None:
            if not granted:
                raise Invalid("auto_approve_s only applies to a grant", "auto_approve_s")
            self._check_duration(auto_approve_s, "auto_approve_s")
        # An approval an MCP task waits on is delivered through the task (the client polls it),
        # not by resuming a hollow turn: skip the resume message.
        has_task = bool(await self.stores.tasks.for_approval(approval_id))
        try:
            decided = await decide_and_enqueue(
                self.stores,
                approval_id,
                principal,
                granted=granted,
                hierarchy=self.hierarchy,
                note=note,
                enqueue=self.auto_resume and not has_task,
                effective_at=eff,
                expires_at=expires,
            )
        except KeyError as e:
            raise NotFound(approval_id) from e
        except ValueError as e:
            raise Conflict(str(e)) from e
        a = decided
        await self.stores.notifications.resolve(approval_id=a.id, at=time.time())
        if review:  # no session to continue, nothing for an orchestrator to time
            return await self._view(a, principal)
        await self._hook("on_approval_decided", a)
        if self.task_hook is not None:
            try:
                await self.task_hook(a.id)
            except Exception:
                log.exception("task hook failed for approval %s", a.id)
        standing_id = None
        if auto_approve_s is not None:
            st = await self._create_standing_row(
                principal,
                requester=a.requested_by,
                gate=a.gate,
                skill=None,
                starts_at=now,
                ends_at=now + auto_approve_s,
                note=f"auto-approve after approval {a.id}",
            )
            standing_id = st.id
        await self._emit(
            a.session_id,
            "approval_decided",
            {
                "approval_id": a.id,
                "skill": a.skill,
                "gate": a.gate,
                **({"tool": a.tool} if a.tool else {}),
                "granted": granted,
                "state": a.state.value,
                "decided_by": principal.subject,
                "decided_by_name": principal.name,
                "note": note,
                "effective_at": a.effective_at,
                "scheduled": bool(a.effective_at and a.effective_at > now),
                "standing_id": standing_id,
            },
        )
        v = await self._view(a, principal)
        if standing_id:
            v["standing_id"] = standing_id
        return v

    async def _emit(self, session_id: str, type_: Any, data: dict[str, Any]) -> None:
        if session_id.startswith(SKILL_UPDATE_SESSION_PREFIX):
            return  # a skill source has no session event log
        evs = await self.stores.events.since(session_id, 0)
        rid = next((s.event.request_id for s in reversed(evs) if s.event.request_id), "")
        await self.stores.events.append(HollowEvent(type_, session_id, rid, data))

    # -- requester actions -----------------------------------------------------------------

    async def _own(self, principal: Principal, approval_id: str) -> Approval:
        a = await self.stores.approvals.get(approval_id)
        if a is None or a.requested_by != principal.subject:
            raise NotFound(approval_id)  # other people's approvals do not exist
        return a

    async def update_summary(
        self, principal: Principal, approval_id: str, summary: str | None, share: bool
    ) -> dict[str, Any]:
        a = await self._own(principal, approval_id)
        if a.state is not ApprovalState.REQUESTED:
            raise Conflict(f"approval {approval_id} already {a.state.value}")
        if a.summary is None:
            await self._summarize(a)
            a = await self._own(principal, approval_id)
        text, source = a.summary, a.summary_source
        if summary is not None:
            clean = " ".join(summary.split())
            if not clean:
                raise Invalid("the summary must not be empty", "summary")
            if len(clean) > MAX_SUMMARY:
                raise Invalid(f"the summary is limited to {MAX_SUMMARY} characters", "summary")
            if clean != a.summary:
                text, source = clean, "requester"
        if text is None:
            raise Conflict("the summary is not ready yet; try again in a moment")
        try:
            a = await self.stores.approvals.update_summary(
                approval_id, summary=text, source=source or "template", shared=share
            )
        except ValueError as e:
            raise Conflict(str(e)) from e
        return await self._view(a, principal)

    async def rerequest(
        self, principal: Principal, approval_id: str, justification: str | None
    ) -> dict[str, Any]:
        """Requester asks again after a rejection or expiry. Raises NotFound, Conflict,
        RerequestLimited, Invalid."""
        a = await self._own(principal, approval_id)
        if a.kind == "skill_update":
            raise Conflict("a skill update review cannot be requested again")
        info = await self._rerequest_info(a)
        if a.state not in (ApprovalState.REJECTED, ApprovalState.EXPIRED):
            raise Conflict(f"approval {approval_id} is {a.state.value}; only a rejected or expired "
                           "approval can be requested again")  # fmt: skip
        if not info["can"]:
            if info["after"] is None and info["used"] < info["max"]:
                raise Conflict(info["reason"] or "this approval cannot be requested again")
            after = info["after"]
            raise RerequestLimited(
                info["reason"] or "re-request limit reached",
                None if after is None else max(1, int(after - time.time() + 0.999)),
            )
        just = " ".join((justification or "").split()) or None
        if just and len(just) > MAX_JUSTIFICATION:
            raise Invalid(f"the justification is limited to {MAX_JUSTIFICATION} characters",
                          "justification")  # fmt: skip
        now = time.time()
        created = await self.stores.approvals.request(
            session_id=a.session_id,
            skill=a.skill,
            gate=a.gate,
            reason=a.reason,
            requested_by=a.requested_by,
            approvers=a.approvers,
            skill_digest=a.skill_digest,
            expires_at=now + self.approval_ttl_s,
            decision_deadline=now + self.cfg.decision_deadline_s,
            supersedes=a.id,
            justification=just,
            shared=self.cfg.summary_review == "optional",
            kind=a.kind,
            tool=a.tool,
            args_digest=a.args_digest,
            call_details=a.call_details,
            args=a.args,
        )
        await self.stores.notifications.resolve(approval_id=a.id, at=now)  # superseded
        await self._summarize(created)
        await self._emit(
            a.session_id,
            "approval_requested",
            {
                "approval_id": created.id,
                "skill": a.skill,
                "gate": a.gate,
                "reason": a.reason,
                "supersedes": a.id,
                "rerequest": True,
                **({"tool": a.tool} if a.tool else {}),
            },
        )
        fresh = await self.stores.approvals.get(created.id)
        return await self._view(fresh or created, principal)

    # -- approver actions: snooze, extend ---------------------------------------------------

    async def _eligible(self, principal: Principal, approval_id: str) -> Approval:
        a = await self._get_visible(principal, approval_id)
        ok, why = rbac.can_approve(principal, a, self.hierarchy)
        if not ok:
            raise rbac.ApprovalForbidden(why)
        if a.state is not ApprovalState.REQUESTED:
            raise Conflict(f"approval {approval_id} already {a.state.value}")
        return a

    async def set_reminder(
        self, principal: Principal, approval_id: str, remind_at: Any
    ) -> dict[str, Any]:
        a = await self._eligible(principal, approval_id)
        now = time.time()
        t = self._parse_future(remind_at, "remind_at", now)
        await self.stores.approvals.set_reminder(
            approval_id, approver=principal.subject, remind_at=t
        )
        await self._hook("on_approval_snoozed", approval_id, principal.subject, t)
        deadline = a.decision_deadline if a.decision_deadline is not None else a.expires_at
        out: dict[str, Any] = {
            "approval_id": approval_id,
            "remind_at": t,
            "decision_deadline": deadline,
            "warning": None,
        }
        if deadline is not None and t > deadline:
            out["warning"] = {
                "code": "reminder-after-deadline",
                "message": "Your reminder is after this request's decision deadline; the request "
                "will expire first unless the deadline is extended.",
                "decision_deadline": deadline,
                "suggested_deadline": t + 3600.0,
                "max_deadline": now + 2 * self.cfg.decision_deadline_s,
            }
        return out

    async def extend_deadline(
        self, principal: Principal, approval_id: str, deadline: Any
    ) -> dict[str, Any]:
        a = await self._eligible(principal, approval_id)
        now = time.time()
        t = self._parse_future(deadline, "deadline", now)
        cap = now + 2 * self.cfg.decision_deadline_s
        if t > cap:
            raise Invalid(
                "the deadline can be at most twice the decision window from now", "deadline"
            )
        cur = a.decision_deadline if a.decision_deadline is not None else a.expires_at
        if cur is not None and t <= cur:
            raise Invalid("the new deadline must be later than the current one", "deadline")
        try:
            a = await self.stores.approvals.extend_deadline(
                approval_id, deadline=t, by=principal.subject
            )
        except ValueError as e:
            raise Conflict(str(e)) from e
        if a.kind != "skill_update":
            await self._hook("on_deadline_extended", approval_id, t)
        await self._emit(
            a.session_id,
            "approval_extended",
            {
                "approval_id": a.id,
                "decision_deadline": t,
                "extended_by": principal.subject,
                "extended_by_name": principal.name,
            },
        )
        return await self._view(a, principal)

    # -- notifications (approver-scoped) ---------------------------------------------------

    def recipients(self, principal: Principal) -> frozenset[str]:
        """The notification addresses this caller may see: their subject and `role:<r>` for each
        (level-expanded) role."""
        return rbac.recipients_of(principal, self.hierarchy)

    async def notification_json(self, n: Notification) -> dict[str, Any]:
        """Wire form. The approval summary is looked up at read time (never stored in the
        notification), so it is only shown while the requester has it released."""
        summary = None
        if n.type == "reminder" and n.approval_id:
            a = await self.stores.approvals.get(n.approval_id)
            summary = a.summary if a is not None and self._released(a) else None
        return {
            "id": n.id,
            "type": n.type,
            "data": dict(n.data),
            "created_at": n.created_at,
            "read_at": n.read_at,
            "resolved_at": n.resolved_at,
            "session_id": n.session_id,
            "approval_id": n.approval_id,
            # Flat copies of the common fields, as the pre-durable API returned them.
            "skill": n.data.get("skill"),
            "gate": n.data.get("gate"),
            "remind_at": n.data.get("remind_at"),
            "summary": summary,
        }

    async def notifications(
        self, principal: Principal, unread_only: bool = False
    ) -> list[dict[str, Any]]:
        rows = await self.stores.notifications.list(
            principal.subject, self.recipients(principal), unread_only=unread_only
        )
        return [await self.notification_json(n) for n in rows]

    async def mark_notifications_read(
        self, principal: Principal, ids: Sequence[str] | None = None
    ) -> int:
        """Marks the caller's own notifications read (never deletes); other people's ids are
        simply not matched."""
        return await self.stores.notifications.mark_read(
            principal.subject, self.recipients(principal), ids, at=time.time()
        )

    async def clear_notifications(self, principal: Principal) -> int:
        return await self.mark_notifications_read(principal, None)

    async def deliver_reminders(self) -> int:
        """Turn due snoozes into durable notifications for exactly the approver who set them
        (the store claims and inserts in one transaction; any process may call this)."""
        return await self.stores.notifications.deliver_due_reminders(
            time.time(), self.stores.approvals
        )

    # -- standing approvals ----------------------------------------------------------------

    def _check_duration(self, seconds: float, field: str) -> None:
        mx = self.cfg.standing_max_duration_s
        if seconds <= 0 or seconds > mx:
            raise Invalid(f"{field} must be between 1 and {int(mx)} seconds", field)

    def is_admin(self, principal: Principal) -> bool:
        return self.hierarchy.meets(principal.roles, "admin")

    async def resolve_requester(self, who: str) -> Principal | str:
        """A username, display name, email or subject -> a subject. Searches principals seen
        authenticating, then falls back to a literal subject that owns a session. Raises Invalid."""
        w = who.strip()
        if not w:
            raise Invalid("requester is required", "requester")
        low = w.lower()
        for p in self.known.values():
            if low in {p.subject.lower(), (p.name or "").lower(), (p.email or "").lower()}:
                return p.subject
        if await self.stores.sessions.list_for_owner(w):
            return w
        raise Invalid(f"unknown user {who!r}: they have not signed in to hollow", "requester")

    async def _create_standing_row(
        self,
        principal: Principal,
        *,
        requester: str,
        gate: str,
        skill: str | None,
        starts_at: float,
        ends_at: float,
        note: str | None,
    ) -> StandingApproval:
        policy = self.policy_for_gate(gate)
        if policy is None:
            raise Invalid(f"unknown gate {gate!r}", "gate")
        probe = Approval(
            id="standing",
            session_id="",
            skill=skill,
            gate=gate,
            reason="",
            requested_by=requester,
            approvers=policy,
        )
        ok, why = rbac.can_approve(principal, probe, self.hierarchy)
        if not ok:
            raise rbac.ApprovalForbidden(why)
        return await self.stores.standing.create(
            StandingApproval(
                id=uuid.uuid4().hex,
                requester=requester,
                gate=gate,
                skill=skill,
                created_by=principal.subject,
                starts_at=starts_at,
                ends_at=ends_at,
                note=note,
            )
        )

    async def create_standing(
        self,
        principal: Principal,
        *,
        requester: str,
        gate: str,
        skill: str | None,
        duration_s: float | None,
        ends_at: Any,
        note: str | None,
    ) -> dict[str, Any]:
        now = time.time()
        if (duration_s is None) == (ends_at in (None, "")):
            raise Invalid("give exactly one of duration_s or ends_at", "duration_s")
        end = (
            now + duration_s
            if duration_s is not None
            else self._parse_future(ends_at, "ends_at", now)
        )
        self._check_duration(end - now, "duration_s" if duration_s is not None else "ends_at")
        subject = await self.resolve_requester(requester)
        st = await self._create_standing_row(
            principal,
            requester=str(subject),
            gate=gate,
            skill=skill or None,
            starts_at=now,
            ends_at=end,
            note=(note or "").strip()[:500] or None,
        )
        return self.standing_json(st)

    def standing_json(self, s: StandingApproval) -> dict[str, Any]:
        who = self.known.get(s.requester)
        by = self.known.get(s.created_by)
        return {
            "id": s.id,
            "requester": s.requester,
            "requester_name": who.name if who else None,
            "gate": s.gate,
            "skill": s.skill,
            "created_by": s.created_by,
            "created_by_name": by.name if by else None,
            "starts_at": s.starts_at,
            "ends_at": s.ends_at,
            "note": s.note,
            "revoked_at": s.revoked_at,
            "revoked_by": s.revoked_by,
            "active": s.active(time.time()),
        }

    async def list_standing(
        self, principal: Principal, scope: str = "mine", include_inactive: bool = False
    ) -> list[dict[str, Any]]:
        now = time.time()
        active_at = None if include_inactive else now
        if scope == "all":
            if not self.is_admin(principal):
                raise rbac.ApprovalForbidden("only admins can list every standing approval")
            rows = await self.stores.standing.list(active_at=active_at)
        elif scope == "covering":
            rows = [
                s
                for s in await self.stores.standing.list(active_at=active_at)
                if s.requester == principal.subject
            ]
        else:
            rows = await self.stores.standing.list(
                created_by=principal.subject, active_at=active_at
            )
        return [self.standing_json(s) for s in rows]

    async def revoke_standing(self, principal: Principal, standing_id: str) -> dict[str, Any]:
        s = await self.stores.standing.get(standing_id)
        if s is None:
            raise NotFound(standing_id)
        if s.created_by != principal.subject and not self.is_admin(principal):
            raise rbac.ApprovalForbidden("only the creator or an admin can revoke this")
        return self.standing_json(
            await self.stores.standing.revoke(standing_id, by=principal.subject, at=time.time())
        )

    async def sweep_expired(self) -> list[Approval]:
        expired = list(await self.stores.approvals.expire_due(time.time()))
        for a in expired:
            await self.stores.notifications.resolve(approval_id=a.id, at=time.time())
            await self._emit(
                a.session_id,
                "approval_decided",
                {
                    "approval_id": a.id,
                    "skill": a.skill,
                    "gate": a.gate,
                    "granted": False,
                    "state": "expired",
                },
            )
        await self.deliver_reminders()
        if self.task_sweep is not None:  # expiries and runners that died, for MCP tasks
            try:
                await self.task_sweep()
            except Exception:
                log.exception("task sweep failed")
        return expired


class OutboxWorker:
    """Delivers `resume` outbox messages to the runtime as APPROVAL_DECIDED invocations run as
    the session owner with no user token. Failures (Busy, runtime down) retry with backoff;
    redelivery is idempotent because the request id derives from the approval id."""

    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        *,
        poll_s: float = 1.0,
        max_backoff_s: float = 300.0,
    ):
        self.stores = stores
        self.client = client
        self.poll_s = poll_s
        self.max_backoff_s = max_backoff_s
        self._stop = asyncio.Event()

    async def run_once(self) -> int:
        msgs = await self.stores.outbox.claim(RESUME_TOPIC, 10, 60.0)
        for m in msgs:
            try:
                sid = m.key
                rec = await self.stores.sessions.get(sid)
                if rec is None:
                    log.warning("dropping resume for unknown session %s", sid)
                    await self.stores.outbox.complete(m.id)
                    continue
                aid = str(m.payload["approval_id"])
                review = await self.stores.approvals.get(aid)
                if review is not None and review.kind == "skill_update":
                    log.warning("dropping resume for skill update review %s", aid)
                    await self.stores.outbox.complete(m.id)
                    continue
                await self.client.invoke(
                    InvokeRequest(
                        InvokeKind.APPROVAL_DECIDED,
                        sid,
                        f"approval:{aid}",
                        rec.owner,
                        prompt=await self.continuation_prompt(aid, m.payload),
                        approval_id=aid,
                        user_token=None,
                    )
                )
                await self.stores.outbox.complete(m.id)
            except Exception as e:
                delay = min(2.0 ** max(m.attempts - 1, 0), self.max_backoff_s)
                if not isinstance(e, Busy):
                    log.warning("resume delivery failed (%s): %s", m.id, e)
                await self.stores.outbox.retry_later(m.id, f"{type(e).__name__}: {e}", delay)
        return len(msgs)

    async def continuation_prompt(self, aid: str, payload: Mapping[str, Any]) -> str | None:
        """Name the approver (not their IdP subject id) in the continuation turn. None lets the
        runtime fall back to its own wording."""
        name = payload.get("decided_by_name")
        a = await self.stores.approvals.get(aid)
        if not name or a is None:
            return None
        if a.tool:
            return tool_continuation(a, str(name))
        if a.state is ApprovalState.GRANTED:
            return f"Approval for {a.skill} was granted by {name}; continue the original request."
        note = f" ({a.note})" if a.note else ""
        return f"Approval for {a.skill} was {a.state.value} by {name}{note}."

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                n = await self.run_once()
            except Exception:
                log.exception("outbox worker iteration failed")
                n = 0
            if n == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self.poll_s)

    def stop(self) -> None:
        self._stop.set()
