"""Assembles the Postgres-backed `Stores` (separate so hollow.store imports without asyncpg)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import asyncpg

from hollow.core.types import Approval
from hollow.store.history import PostgresHistoryStore
from hollow.store.ledger import PostgresLedgerStore
from hollow.store.migrate import migrate
from hollow.store.notifications import PostgresNotificationStore
from hollow.store.postgres import (
    PostgresApprovalStore,
    PostgresAuditLog,
    PostgresEventLog,
    PostgresOutbox,
    PostgresSessionLease,
    PostgresSessionStore,
    PostgresStandingApprovalStore,
    PostgresTranscriptStore,
    create_pool,
    decide_in,
    enqueue_in,
)
from hollow.store.skill_versions import PostgresSkillVersionStore
from hollow.store.stores import Stores
from hollow.store.tasks import PostgresTaskStore


async def open_postgres(dsn: str, *, run_migrations: bool = True) -> Stores:
    if run_migrations:
        await migrate(dsn)
    pool: asyncpg.Pool = await create_pool(dsn)
    events = PostgresEventLog(pool, dsn)
    notifications = PostgresNotificationStore(pool, dsn)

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
        # ONE connection, ONE transaction: any exception below (unknown/already-decided
        # approval, unserialisable payload, ...) rolls back both the decision and the outbox row.
        async with pool.acquire() as conn, conn.transaction():
            approval = await decide_in(
                conn, approval_id, granted=granted, decided_by=decided_by, note=note,
                effective_at=effective_at, expires_at=expires_at,
            )  # fmt: skip
            await enqueue_in(conn, topic, key, payload, dedupe_key, not_before)
            return approval

    async def close() -> None:
        await events.aclose()
        await notifications.aclose()
        await pool.close()

    return Stores(
        sessions=PostgresSessionStore(pool),
        events=events,
        approvals=PostgresApprovalStore(pool),
        transcripts=PostgresTranscriptStore(pool),
        leases=PostgresSessionLease(pool),
        outbox=PostgresOutbox(pool),
        audit=PostgresAuditLog(pool),
        standing=PostgresStandingApprovalStore(pool),
        notifications=notifications,
        skill_versions=PostgresSkillVersionStore(pool),
        ledgers=PostgresLedgerStore(pool),
        tasks=PostgresTaskStore(pool),
        history=PostgresHistoryStore(pool),
        _decide_and_enqueue=decide_and_enqueue,
        _closer=close,
    )
