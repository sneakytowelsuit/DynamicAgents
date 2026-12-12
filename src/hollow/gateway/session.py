"""What the gateway needs to serve one request for one hollow session.

The gateway is stateless (SEP-2567): every request carries a capability token naming the hollow
session and its owner, and the session's state is read from the stores (`StoreSessionResolver`
in hollow.gateway.resolver), not from a warm harness process. A harness that IS warm may still
offer its live turn (`LiveTurns`) so the gateway can use the turn's richer request context (the
user token for `user`-mode credentials) and put events on the turn's stream; that is a cache,
never a requirement.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hollow.core.types import CapabilityLedger, Problem, RequestContext, SkillManifest
from hollow.gateway.tokens import Capability


@dataclass
class SessionHandle:
    """One session as the gateway sees it for the duration of a request. `ledger` is built from
    the durable ledger store on every request (it is the authority); `request` is the live
    turn's context when the harness is warm, else one rebuilt from the stored session."""

    session_id: str
    request: RequestContext
    ledger: CapabilityLedger
    workspace: Path
    skills_dir: Path
    visible: Mapping[str, SkillManifest]  # skills the session owner may see (policy), not ledger
    emit: Callable[..., None]  # emit(type, **data): a HollowEvent on the session's event log
    owner: str = ""  # Principal.subject of the session owner
    live: bool = False  # backed by a running harness turn
    loaded: set[str] = field(default_factory=set)  # skills in the durable ledger (any tools)
    #: materialize these visible skills' files under `skills_dir` (script tools need them)
    ensure_files: Callable[[list[str]], Awaitable[None]] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class SessionRefused(Exception):
    """The session cannot be served (unknown, or the token's subject does not own it)."""

    def __init__(self, problem: Problem):
        super().__init__(problem.detail or problem.title or "session refused")
        self.problem = problem


@runtime_checkable
class SessionResolver(Protocol):
    async def resolve(self, cap: Capability) -> SessionHandle:
        """Raises SessionRefused."""
        ...


@dataclass
class LiveTurn:
    request: RequestContext
    emit: Callable[..., None]
    workspace: Path


@runtime_checkable
class LiveTurns(Protocol):
    def live_turn(self, session_id: str) -> LiveTurn | None:
        """The running turn of a warm session, else None (cold, or between turns)."""
        ...
