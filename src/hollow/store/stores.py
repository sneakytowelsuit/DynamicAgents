"""`Stores`: the stores bundled, plus the one cross-store transaction we need."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator, Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

from hollow.core.types import (
    Approval,
    ApprovalStore,
    AuditLog,
    EventLog,
    LedgerStore,
    NotificationStore,
    Outbox,
    SessionLease,
    SessionStore,
    SkillVersionStore,
    StandingApprovalStore,
    TaskStore,
    TranscriptStore,
)
from hollow.store.history import HistoryStore

_Closer = Callable[[], Awaitable[None]]


@dataclass
class Stores:
    sessions: SessionStore
    events: EventLog
    approvals: ApprovalStore
    transcripts: TranscriptStore
    leases: SessionLease
    outbox: Outbox
    audit: AuditLog
    standing: StandingApprovalStore
    notifications: NotificationStore
    skill_versions: SkillVersionStore  # remote (SEP-2640) skill versions + review state
    ledgers: LedgerStore  # durable session ledger (loaded skills + unlocked tools)
    tasks: TaskStore  # durable MCP tasks (SEP-2663/2848)
    history: HistoryStore  # append-only event history for Dogwood policy gates
    # Backend-specific pieces, filled in by open_stores (not part of the public surface).
    _decide_and_enqueue: Callable[..., Awaitable[Approval]] = field(repr=False, default=None)  # type: ignore[assignment]
    _closer: _Closer | None = field(repr=False, default=None)

    async def decide_and_enqueue(
        self,
        approval_id: str,
        *,
        granted: bool,
        decided_by: str,
        note: str | None = None,
        topic: str,
        key: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
        effective_at: float | None = None,
        expires_at: float | None = None,
        not_before: float | None = None,
    ) -> Approval:
        """Decide an approval AND enqueue an outbox message atomically (DESIGN: "same
        transaction"). If either fails neither happens: KeyError (unknown approval) /
        ValueError (already decided) leave no outbox row; a failing enqueue (e.g. a payload
        that is not JSON) leaves the approval REQUESTED. No authorization here."""
        return await self._decide_and_enqueue(
            approval_id, granted=granted, decided_by=decided_by, note=note,
            topic=topic, key=key, payload=payload, dedupe_key=dedupe_key,
            effective_at=effective_at, expires_at=expires_at, not_before=not_before,
        )  # fmt: skip

    async def aclose(self) -> None:
        if self._closer is not None:
            closer, self._closer = self._closer, None
            await closer()


class _Opening:
    """Returned by open_stores(): usable as `async with ...` OR as `await ...`."""

    def __init__(self, dsn: str | None, migrate: bool) -> None:
        self._dsn, self._migrate = dsn, migrate
        self._stores: Stores | None = None

    async def _open(self) -> Stores:
        if self._dsn is None:
            return _open_memory()
        from hollow.store.postgres_stores import open_postgres  # lazy: asyncpg is optional

        return await open_postgres(self._dsn, run_migrations=self._migrate)

    def __await__(self) -> Generator[Any, None, Stores]:
        return self._open().__await__()

    async def __aenter__(self) -> Stores:
        self._stores = await self._open()
        return self._stores

    async def __aexit__(
        self, et: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._stores is not None:
            await self._stores.aclose()


def open_stores(dsn: str | None = None, *, migrate: bool = True) -> _Opening:
    """None -> in-memory; a postgres:// DSN -> Postgres (migrations applied first unless
    migrate=False)."""
    return _Opening(dsn, migrate)


def _open_memory() -> Stores:
    from hollow.store.history import MemoryHistoryStore
    from hollow.store.ledger import MemoryLedgerStore
    from hollow.store.memory import (
        MemoryApprovalStore,
        MemoryAuditLog,
        MemoryEventLog,
        MemoryOutbox,
        MemorySessionLease,
        MemorySessionStore,
        MemoryStandingApprovalStore,
        MemoryTranscriptStore,
    )
    from hollow.store.notifications import MemoryNotificationStore
    from hollow.store.skill_versions import MemorySkillVersionStore
    from hollow.store.tasks import MemoryTaskStore

    approvals, outbox = MemoryApprovalStore(), MemoryOutbox()

    async def decide_and_enqueue(
        approval_id: str,
        *,
        granted: bool,
        decided_by: str,
        note: str | None,
        topic: str,
        key: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
        effective_at: float | None = None,
        expires_at: float | None = None,
        not_before: float | None = None,
    ) -> Approval:
        # Emulated transaction: enqueue first (it can fail on a bad payload, before anything
        # is decided), then decide; if decide fails, undo the enqueue.
        if await approvals.get(approval_id) is None:
            raise KeyError(f"unknown approval {approval_id!r}")
        fresh = dedupe_key not in outbox._dedupe
        await outbox.enqueue(topic, key, payload, dedupe_key=dedupe_key, not_before=not_before)
        try:
            return await approvals.decide(
                approval_id, granted=granted, decided_by=decided_by, note=note,
                effective_at=effective_at, expires_at=expires_at,
            )  # fmt: skip
        except BaseException:
            if fresh:
                outbox._discard(dedupe_key)
            raise

    return Stores(
        sessions=MemorySessionStore(),
        events=MemoryEventLog(),
        approvals=approvals,
        transcripts=MemoryTranscriptStore(),
        leases=MemorySessionLease(),
        outbox=outbox,
        audit=MemoryAuditLog(),
        standing=MemoryStandingApprovalStore(),
        notifications=MemoryNotificationStore(),
        skill_versions=MemorySkillVersionStore(),
        ledgers=MemoryLedgerStore(),
        tasks=MemoryTaskStore(),
        history=MemoryHistoryStore(),
        _decide_and_enqueue=decide_and_enqueue,
    )
