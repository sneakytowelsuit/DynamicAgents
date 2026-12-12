"""StoreSessionResolver: serve a gateway request from the stores, with no warm harness session.

Everything the gateway needs about a hollow session is durable: the session record (owner,
policy) in `SessionStore`, the ledger in `LedgerStore`, approvals in `ApprovalStore`, skills from
the configured sources. The capability token names the session and the principal it was issued
for; the resolver refuses a session whose owner is not that principal.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hollow.core import problems as P
from hollow.core.gates import check_policy
from hollow.core.types import (
    ApprovalState,
    ApprovalStore,
    CapabilityLedger,
    EventLog,
    HollowEvent,
    LedgerStore,
    RequestContext,
    SessionRecord,
    SessionStore,
    SkillManifest,
    SkillSource,
    server_trusted,
)
from hollow.gateway.problems import PROBLEM_SESSION_OWNER, PROBLEM_SESSION_UNKNOWN, problem
from hollow.gateway.session import LiveTurns, SessionHandle, SessionRefused
from hollow.gateway.tokens import Capability
from hollow.sources.base import materialize

log = logging.getLogger(__name__)


class StoreSessionResolver:
    def __init__(
        self,
        *,
        sessions: SessionStore,
        ledgers: LedgerStore,
        approvals: ApprovalStore,
        sources: SkillSource,
        events: EventLog | None,
        ledger_factory: Callable[[Sequence[str]], CapabilityLedger],
        base_tools: Sequence[str],
        workspace_for: Callable[[str], Path],
        skills_subdir: str,
        hierarchy: Any,
        trusted_attributes: Mapping[str, Any] | None = None,
        base_uri: str = P.DEFAULT_BASE_URI,
        live: LiveTurns | None = None,
        list_ttl_s: float = 2.0,
    ):
        self.sessions = sessions
        self.ledgers = ledgers
        self.approvals = approvals
        self.sources = sources
        self.events = events
        self.ledger_factory = ledger_factory
        self.base_tools = tuple(base_tools)
        self.workspace_for = workspace_for
        self.skills_subdir = skills_subdir.strip("/")
        self.hierarchy = hierarchy
        self.trusted_attributes = dict(trusted_attributes or {})
        self.base_uri = base_uri
        self.live = live
        self._list_ttl_s = list_ttl_s
        self._listing: tuple[float, list[SkillManifest]] | None = None
        self._bg: set[asyncio.Task[None]] = set()

    async def _all_skills(self) -> list[SkillManifest]:
        now = time.monotonic()
        if self._listing is not None and now - self._listing[0] < self._list_ttl_s:
            return self._listing[1]
        skills = list(await self.sources.list_skills())
        self._listing = (now, skills)
        return skills

    async def resolve(self, cap: Capability) -> SessionHandle:
        record = await self.sessions.get(cap.session_id)
        if record is None:
            raise SessionRefused(
                problem(
                    PROBLEM_SESSION_UNKNOWN,
                    "This hollow session does not exist.",
                    base_uri=self.base_uri,
                    session_id=cap.session_id,
                )
            )
        if record.owner.subject != cap.subject:
            # Same wording as "unknown": do not confirm that someone else's session exists.
            log.warning("capability token for %s names a non-owner", cap.session_id)
            raise SessionRefused(
                problem(
                    PROBLEM_SESSION_OWNER,
                    "This hollow session does not exist.",
                    base_uri=self.base_uri,
                    session_id=cap.session_id,
                )
            )
        visible = {
            m.name: m
            for m in await self._all_skills()
            if check_policy(record.policy, m.name).verdict.value == "allow"
        }
        ledger = self.ledger_factory(self.base_tools)
        loaded: set[str] = set()
        for e in await self.ledgers.load(cap.session_id):
            m = visible.get(e.skill)
            if m is None:
                continue  # no longer visible to the owner
            if e.digest and m.digest and e.digest != m.digest:
                continue  # the skill changed since it was loaded: it must load again
            ledger.unlock(m)
            loaded.add(e.skill)
        live = self.live.live_turn(cap.session_id) if self.live is not None else None
        workspace = (live.workspace if live else self.workspace_for(cap.session_id)).resolve()
        request = live.request if live else await self._request(record, cap, visible)
        skills_dir = workspace / self.skills_subdir
        return SessionHandle(
            session_id=cap.session_id,
            request=request,
            ledger=ledger,
            workspace=workspace,
            skills_dir=skills_dir,
            visible=visible,
            emit=live.emit if live else self._emit_cold(cap),
            owner=record.owner.subject,
            live=live is not None,
            loaded=loaded,
            ensure_files=lambda names: self._ensure_files(skills_dir, visible, names),
        )

    async def _request(
        self, record: SessionRecord, cap: Capability, visible: Mapping[str, SkillManifest]
    ) -> RequestContext:
        approvals = await self.approvals.list_for_session(record.id)
        return RequestContext(
            record.id,
            cap.request_id,
            record.owner,
            "",
            record.policy,
            approvals=self.approvals,
            rbac=self.hierarchy,
            extra={
                "user_token": None,  # no turn is running: nobody is present to act as
                "user_present": False,
                "approval_ids": [a.id for a in approvals if a.state is ApprovalState.GRANTED],
                "visible_skills": tuple(visible),
                "cold": True,
            },
            trusted=server_trusted(record.owner, self.trusted_attributes),
        )

    def _emit_cold(self, cap: Capability) -> Callable[..., None]:
        def emit(type_: str, **data: Any) -> None:
            if self.events is None:
                return
            ev = HollowEvent(type_, cap.session_id, cap.request_id, data)  # type: ignore[arg-type]
            task = asyncio.get_running_loop().create_task(self._append(ev))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

        return emit

    async def _append(self, ev: HollowEvent) -> None:
        try:
            assert self.events is not None
            await self.events.append(ev)
        except Exception:
            log.exception("could not append a gateway event for %s", ev.session_id)

    async def _ensure_files(
        self, skills_dir: Path, visible: Mapping[str, SkillManifest], names: list[str]
    ) -> None:
        """Write the named visible skills' files under the session workspace when missing (a
        cold session's workspace may not have been materialized by a turn yet)."""
        missing = [n for n in names if n in visible and not (skills_dir / n / "SKILL.md").is_file()]
        if not missing:
            return
        bundles = await asyncio.gather(*(self.sources.fetch(n) for n in missing))
        await asyncio.to_thread(materialize, bundles, skills_dir)
