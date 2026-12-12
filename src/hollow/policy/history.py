"""Writing the event history (docs/policy-dogwood.md): what hollow's enforcement points record
about each tool call, skill load and approval, for Dogwood gates to replay.

Trust rules, all enforced here:

* the timestamp is hollow's clock (`clock`), never a value from the caller;
* principal and session come from the authenticated `RequestContext`, never from arguments or
  client hints (`RequestContext.policy.client_hints` is not read anywhere in this module);
* of a call's arguments only the operator-declared `history.record_fields` are kept, typed and
  length-capped; everything else is dropped before anything is stored;
* tags are derived by operator rules (`history.tags`) from the real arguments, so a model cannot
  invent one by wording its arguments differently from what the rule matches.

This module does not import dogwood-aws: the history is useful (and written) without it.
"""

from __future__ import annotations

import logging
import posixpath
import re
import time
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from hollow.core.toolgate import args_digest
from hollow.core.types import Approval, RequestContext, RoleHierarchy, ToolCall
from hollow.store.history import HistoryEvent, HistoryStore, HistoryTx

if TYPE_CHECKING:
    from hollow.core.config import HistoryConfig, TagConfig

log = logging.getLogger(__name__)

#: hollow's own action ids (everything else is a tool's full name as the harness spells it).
APPROVAL_ACTION = "approval"
SKILL_LOAD_ACTION = "skill_load"
SKILL_ROUTE_ACTION = "skill_route"
PRECONDITION_ACTION = "precondition"
TAG_ACTION = "tag"
MAX_FIELD_CHARS = 512


_NOT_IDENT = re.compile(r"[^A-Za-z0-9_]")
_NOT_IDENT_KEEP_GLOB = re.compile(r"[^A-Za-z0-9_*?\[\]]")


def action_id(name: str) -> str:
    """The Cedar action id of a tool: its full name with every character outside `[A-Za-z0-9_]`
    replaced by `_` (Dogwood's schema generator only takes identifiers), `_` in front of a
    leading digit. `mcp__tickets__close_stale_tickets` is its own id; `mcp__web-search__go` is
    `mcp__web_search__go`. Two names that differ only in such characters share an action."""
    out = _NOT_IDENT.sub("_", name)
    return f"_{out}" if not out or out[0].isdigit() else out


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Path glob: `*` and `?` stay inside one segment, `**` crosses directories, and a leading
    `**/` also matches no directory at all (`**/.env` matches `.env`)."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out), re.DOTALL)


class Tagger:
    """`history.tags` compiled: which derived tags a call carries."""

    def __init__(self, tags: Mapping[str, TagConfig]):
        self._rules = [
            (name, tuple(t.tools), t.field, tuple(glob_to_regex(g) for g in t.glob))
            for name, t in tags.items()
        ]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(n for n, *_ in self._rules)

    def tags_for(self, name: str, args: Mapping[str, Any]) -> tuple[str, ...]:
        out = []
        for tag, tools, fld, regexes in self._rules:
            if not any(fnmatchcase(name, g) for g in tools):
                continue
            if fld is not None:
                value = args.get(fld)
                if not isinstance(value, str):
                    continue
                norm = posixpath.normpath(value) if value else value
                if not any(r.fullmatch(norm) or r.fullmatch(value) for r in regexes):
                    continue
            out.append(tag)
        return tuple(out)


def coerce(value: Any, typ: str) -> Any | None:
    """A declared field value as its declared type, or None when it does not fit (the field is
    then left out of the event: never an error, never a guess)."""
    if typ == "long":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"-?\d{1,18}", value.strip()):
            return int(value)
        return None
    if typ == "bool":
        return value if isinstance(value, bool) else None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        return value[:MAX_FIELD_CHARS]
    return None


def history_enabled(config: Any) -> bool:
    """History is on when `history.enabled` says so, else whenever a dogwood gate exists."""
    on = config.history.enabled
    return bool(config.dogwood_gates) if on is None else on


def principal_of(ctx: RequestContext) -> str:
    """The authenticated subject (operator-set `trusted.subject` first, as the AuthZEN gate)."""
    return str(ctx.trusted.get("subject") or ctx.principal.subject)


class HistoryRecorder:
    """Builds and writes history events. One per host; the enforcement points call it."""

    def __init__(
        self,
        store: HistoryStore,
        config: HistoryConfig,
        *,
        harness: str,
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.config = config
        self.harness = harness
        self.clock = clock
        self.tagger = Tagger(config.tags)
        self._fields = tuple(
            (pat, tuple(_split(n) for n in names)) for pat, names in config.record_fields.items()
        )
        self._last_prune = 0.0

    # -- projection ---------------------------------------------------------------------

    def field_types(self, name: str) -> dict[str, str]:
        """Declared (field -> type) for a tool: the union over every matching glob."""
        out: dict[str, str] = {}
        for pat, decl in self._fields:
            if fnmatchcase(name, pat):
                for fld, typ in decl:
                    out.setdefault(fld, typ)
        return out

    def field_types_for_id(self, aid: str) -> dict[str, str]:
        """Like `field_types`, for a Cedar action id: each configured pattern is read through
        `action_id` (glob characters kept) so a policy that names `mcp__web_search__go` finds the
        fields declared for `mcp__web-search__*`."""
        out: dict[str, str] = {}
        for pat, decl in self._fields:
            if fnmatchcase(aid, _NOT_IDENT_KEEP_GLOB.sub("_", pat)):
                for fld, typ in decl:
                    out.setdefault(fld, typ)
        return out

    def project(self, call: ToolCall) -> tuple[dict[str, Any], tuple[str, ...], str]:
        """(declared fields, tags, call key) of a tool call. Nothing else leaves the call."""
        fields: dict[str, Any] = {}
        for fld, typ in self.field_types(call.name).items():
            if fld in call.args:
                v = coerce(call.args[fld], typ)
                if v is not None:
                    fields[fld] = v
        return (
            fields,
            self.tagger.tags_for(call.name, call.args),
            call.args_digest or args_digest(call.args),
        )

    # -- events -------------------------------------------------------------------------

    def event(
        self,
        ctx: RequestContext,
        *,
        action: str,
        kind: str,
        status: str,
        tool: str | None = None,
        server: str | None = None,
        gate: str | None = None,
        call_key: str = "",
        fields: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        principal: str | None = None,
        session_id: str | None = None,
    ) -> HistoryEvent:
        agent = ctx.trusted.get("agent")
        return HistoryEvent(
            ts=self.clock(),
            session_id=session_id or ctx.session_id,
            principal=principal or principal_of(ctx),
            harness=self.harness,
            agent=str(agent) if agent else None,
            gate=gate,
            action=action,
            tool=tool,
            server=server,
            kind=kind,  # type: ignore[arg-type]
            status=status,
            call_key=call_key,
            fields=dict(fields or {}),
            tags=tuple(tags),
        )

    def request_event(
        self, ctx: RequestContext, call: ToolCall, *, status: str, gate: str | None = None
    ) -> HistoryEvent:
        fields, tags, key = self.project(call)
        return self.event(
            ctx,
            action=call.name,
            kind="request",
            status=status,
            tool=call.tool if call.tool is not None else call.name,
            server=call.server,
            gate=gate,
            call_key=key,
            fields=fields,
            tags=tags,
        )

    async def _safe(self, what: str, coro: Any) -> HistoryEvent | None:
        """History writes never break the call they describe (it already happened, or is about
        to); a failure is logged loudly because later decisions will not see the event."""
        try:
            return await coro
        except Exception:
            log.exception("history write failed (%s); policies will not see this event", what)
            return None

    async def record_request(
        self, ctx: RequestContext, call: ToolCall, *, status: str = "allowed"
    ) -> None:
        """A request no Dogwood gate judged (gate NULL: every gate sees it)."""
        await self._safe("request", self.store.append(self.request_event(ctx, call, status=status)))
        await self._prune_maybe()

    async def record_result(self, ctx: RequestContext, call: ToolCall, *, ok: bool) -> None:
        """The call ran: a `response` (it succeeded) or an `error` event."""
        fields, tags, key = self.project(call)
        ev = self.event(
            ctx,
            action=call.name,
            kind="response" if ok else "error",
            status="ok" if ok else "error",
            tool=call.tool if call.tool is not None else call.name,
            server=call.server,
            call_key=key,
            fields=fields,
            tags=tags,
        )
        await self._safe("result", self.store.append(ev))

    async def record_skill_load(self, ctx: RequestContext, skill: str) -> None:
        ev = self.event(
            ctx,
            action=SKILL_LOAD_ACTION,
            kind="response",
            status="ok",
            fields={"skill": skill[:MAX_FIELD_CHARS]},
        )
        await self._safe("skill load", self.store.append(ev))

    def approval_event(
        self,
        approval: Approval,
        *,
        decided_by_level: str | None,
        rank: int,
        ts: float | None = None,
    ) -> HistoryEvent:
        """A granted approval as a fact: trusted server data (the approval row, the deciding
        principal's level) with the server clock. Never anything the requester typed."""
        return HistoryEvent(
            ts=self.clock() if ts is None else ts,
            session_id=approval.session_id,
            principal=approval.requested_by,
            harness=self.harness,
            action=APPROVAL_ACTION,
            kind="response",
            status="ok",
            tool=approval.tool,
            call_key=approval.args_digest or "",
            fields={
                "gate": approval.gate,
                "tool": approval.tool or "",
                "scope": "call" if approval.args_digest else "tool",
                "decided_by": approval.decided_by or "",
                "decided_by_level": decided_by_level or "unknown",
                "decided_by_rank": rank,
            },
        )

    async def record_approval(
        self,
        approval: Approval,
        *,
        decided_by_roles: frozenset[str] | None = None,
        hierarchy: RoleHierarchy | None = None,
    ) -> HistoryEvent | None:
        """A granted approval (deduplicated by approval id, so the decision path and the gate's
        own re-evaluation can both call it). Without the decider's roles the level is
        "unknown" with rank -1, which no policy comparison accepts."""
        level, rank = None, -1
        if decided_by_roles is not None and hierarchy is not None:
            level = hierarchy.level_of(decided_by_roles)
            rank = hierarchy.rank(level) if level else -1
        ev = self.approval_event(approval, decided_by_level=level, rank=rank)
        return await self._safe(
            "approval", self.store.append(ev, dedupe_key=f"approval:{approval.id}")
        )

    # -- retention ----------------------------------------------------------------------

    async def _prune_maybe(self) -> None:
        now = self.clock()
        if now - self._last_prune < 60.0:
            return
        self._last_prune = now
        await self.prune()

    async def prune(self) -> int:
        """Delete events older than the longest window policies may look back (`max_horizon`)."""
        try:
            return await self.store.prune(self.clock() - self.config.horizon_s)
        except Exception:
            log.exception("history prune failed")
            return 0


def _split(entry: str) -> tuple[str, str]:
    name, _, typ = entry.partition(":")
    return name, typ or "string"


def has_dogwood_gate(registry: Any, outcomes: Sequence[Any]) -> bool:
    """Did a Dogwood gate judge this call? (It then wrote its own request row.)"""
    for o in outcomes:
        spec = registry.get(o.gate)
        if spec is not None and getattr(spec.predicate, "dogwood", False):
            return True
    return False


__all__ = [
    "APPROVAL_ACTION",
    "action_id",
    "PRECONDITION_ACTION",
    "SKILL_LOAD_ACTION",
    "SKILL_ROUTE_ACTION",
    "TAG_ACTION",
    "HistoryRecorder",
    "HistoryTx",
    "Tagger",
    "coerce",
    "glob_to_regex",
    "has_dogwood_gate",
    "history_enabled",
    "principal_of",
]
