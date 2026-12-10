"""What the gateway needs from the warm session that owns a call."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hollow.core.types import CapabilityLedger, RequestContext, SkillManifest


@dataclass
class SessionHandle:
    """A live turn of a warm session. Built by the harness adapter on demand, so the gateway
    always sees the current ledger, request context (user_token, approvals) and visible skills."""

    session_id: str
    request: RequestContext
    ledger: CapabilityLedger
    workspace: Path
    skills_dir: Path
    visible: Mapping[str, SkillManifest]
    emit: Callable[..., None]  # emit(type, **data): a HollowEvent on this turn's stream
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class SessionProvider(Protocol):
    def gateway_session(self, session_id: str) -> SessionHandle | None:
        """None when the session is cold or has no turn running."""
        ...
