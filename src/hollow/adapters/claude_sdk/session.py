"""Per-session state for the Claude SDK adapter. No module-level state: N sessions in parallel."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hollow.core.types import CapabilityLedger, HollowEvent, LedgerStore, Plan, SkillManifest


@dataclass
class SessionState:
    session_id: str
    workspace: Path
    skills_dir: Path
    ledger: CapabilityLedger
    plan: Plan | None = None
    #: durable ledger the unlocks are written through to (the gateway reads it); None: memory only
    ledgers: LedgerStore | None = None
    visible: dict[str, SkillManifest] = field(default_factory=dict)
    loaded: set[str] = field(default_factory=set)  # skills whose LOAD gates passed
    #: Events produced inside hooks; the run loop drains this alongside SDK messages.
    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    halt_reasons: list[str] | None = None  # set when a hook halted the request
    #: set when a hook returned `defer`: the turn ends as `tool_deferred` and resumes later
    deferred: str | None = None
    deferred_text: str | None = None
    #: Set by the adapter once a client exists: interrupts the in-flight turn.
    interrupt: Callable[[], Awaitable[None]] | None = None
    client: Any = None
    signature: tuple[Any, ...] | None = None
    sdk_session_id: str | None = None
    gateway_token: str | None = None  # capability token the connected client carries
    last_used: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one turn at a time per session

    def update_plan(self, plan: Plan) -> None:
        self.plan = plan
        self.visible = {m.name: m for m in plan.visible_skills}
        # Read by the gate engine to validate `GateResult.suggest` (only visible skills).
        plan.request.extra["visible_skills"] = tuple(self.visible)
        self.halt_reasons = None
        self.deferred = self.deferred_text = None

    def emit(self, type_: str, **data: Any) -> None:
        assert self.plan is not None
        req = self.plan.request
        self.queue.put_nowait(("event", HollowEvent(type_, req.session_id, req.request_id, data)))  # type: ignore[arg-type]
