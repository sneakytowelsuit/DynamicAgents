"""Durable notifications (docs/wave4.md section 1): memory and Postgres `NotificationStore`.

`deliver_due_reminders` is the one piece of cross-store work: it claims due `approval_reminders`
rows and inserts the notifications in ONE transaction (Postgres: `FOR UPDATE SKIP LOCKED`), so any
process (API, outbox sweeper, standalone Temporal worker) can call it, concurrently, and each
reminder yields exactly one notification (also guarded by the UNIQUE dedupe key).

Push: Postgres `pg_notify('hollow_notifications', <notification id>)` inside the inserting
transaction (and again when a row is resolved, so live feeds drop it). Each store instance
holds ONE dedicated LISTEN connection and fans out to its
subscribers (like `PostgresEventLog`). The memory store fans out directly. A notification on the
channel is a hint carrying only the id; the row is re-read, so no data travels through NOTIFY.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from hollow.core.types import (
    ApprovalState,
    ApprovalStore,
    Notification,
    NotificationType,
)

if TYPE_CHECKING:
    import asyncpg

NOTIFICATION_CHANNEL = "hollow_notifications"


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def reminder_key(approval_id: str, approver: str, remind_at: float) -> str:
    return f"reminder:{approval_id}:{approver}:{remind_at!r}"


def reminder_data(skill: str | None, gate: str, remind_at: float) -> dict[str, Any]:
    # Only identifiers: the web fetches the approval itself (visibility rules apply there).
    return {"skill": skill, "gate": gate, "remind_at": remind_at}


class Subscription:
    """A live feed for a recipient set. Registered the moment it is created (so nothing is
    missed between creating it and reading backlog); iterate it with `async for`; `aclose()`
    frees it."""

    def __init__(self, owner: _Fanout, recipients: Collection[str]) -> None:
        self._owner = owner
        self.recipients = frozenset(recipients)
        self._queue: asyncio.Queue[Notification] = asyncio.Queue()
        self._closed = False
        owner._subs.add(self)

    def _push(self, n: Notification) -> None:
        if not self._closed:
            self._queue.put_nowait(n)

    async def start(self) -> None:
        await self._owner._ensure_listening()

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> Notification:
        await self.start()
        if self._closed:
            raise StopAsyncIteration
        return await self._queue.get()

    async def aclose(self) -> None:
        self._closed = True
        self._owner._subs.discard(self)


class _Fanout:
    def __init__(self) -> None:
        self._subs: set[Subscription] = set()

    async def _ensure_listening(self) -> None:  # memory: nothing to do
        return None

    def _publish(self, n: Notification) -> None:
        """Every live subscriber whose recipient set contains the notification's recipient."""
        for sub in tuple(self._subs):
            if n.recipient in sub.recipients:
                sub._push(n)

    def subscribe(self, recipients: Collection[str]) -> Subscription:
        return Subscription(self, recipients)


# --------------------------------------------------------------------------- memory


class MemoryNotificationStore(_Fanout):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[Notification] = []
        self._keys: set[str] = set()
        self._reads: dict[tuple[str, str], float] = {}  # (notification id, viewer) -> read_at
        self._lock = asyncio.Lock()

    async def add(self, n: Notification) -> Notification | None:
        async with self._lock:
            return self._add(n)

    def _add(self, n: Notification) -> Notification | None:
        if n.dedupe_key is not None:
            if n.dedupe_key in self._keys:
                return None
            self._keys.add(n.dedupe_key)
        n = replace(n, read_at=None)  # read state is per viewer (`_reads`)
        self._rows.append(n)
        self._publish(n)
        return n

    async def deliver_due_reminders(self, now: float, approvals: ApprovalStore) -> int:
        async with self._lock:
            # `due_reminders` removes the rows atomically under the approval store's own lock;
            # inserting here is synchronous, so no other caller can interleave.
            n = 0
            for aid, approver, remind_at in await approvals.due_reminders(now):
                a = await approvals.get(aid)
                if a is None or a.state is not ApprovalState.REQUESTED:
                    continue
                made = self._add(
                    Notification(
                        id=new_id(),
                        recipient=approver,
                        type="reminder",
                        data=reminder_data(a.skill, a.gate, remind_at),
                        created_at=time.time(),
                        dedupe_key=reminder_key(aid, approver, remind_at),
                        session_id=a.session_id,
                        approval_id=aid,
                    )
                )
                n += made is not None
            return n

    async def list(
        self,
        viewer: str,
        recipients: Collection[str],
        *,
        unread_only: bool = False,
        include_resolved: bool = False,
    ) -> Sequence[Notification]:
        out = []
        for n in self._rows:
            if n.recipient not in recipients:
                continue
            seen = self._reads.get((n.id, viewer))
            if (unread_only and seen is not None) or (
                n.resolved_at is not None and not include_resolved
            ):
                continue
            out.append(replace(n, read_at=seen))
        return out

    async def mark_read(
        self, viewer: str, recipients: Collection[str], ids: Sequence[str] | None, *, at: float
    ) -> int:
        want = None if ids is None else set(ids)
        count = 0
        async with self._lock:
            for n in self._rows:
                key = (n.id, viewer)
                if (
                    n.recipient in recipients
                    and key not in self._reads
                    and (want is None or n.id in want)
                ):
                    self._reads[key] = at
                    count += 1
        return count

    async def resolve(
        self,
        *,
        approval_id: str | None = None,
        session_id: str | None = None,
        type: NotificationType | None = None,  # noqa: A002
        at: float,
    ) -> int:
        if approval_id is None and session_id is None:
            raise ValueError("resolve needs approval_id and/or session_id")
        count = 0
        async with self._lock:
            for i, n in enumerate(self._rows):
                if (
                    n.resolved_at is None
                    and (approval_id is None or n.approval_id == approval_id)
                    and (session_id is None or n.session_id == session_id)
                    and (type is None or n.type == type)
                ):
                    self._rows[i] = replace(n, resolved_at=at)
                    self._publish(self._rows[i])  # live feeds drop it at once
                    count += 1
        return count


# --------------------------------------------------------------------------- postgres


def _note(r: asyncpg.Record, read_at: float | None = None) -> Notification:
    return Notification(
        id=r["id"],
        recipient=r["recipient"],
        type=r["type"],
        data=r["data"],
        created_at=r["created_at"],
        dedupe_key=r["dedupe_key"],
        read_at=read_at,
        resolved_at=r["resolved_at"],
        session_id=r["session_id"],
        approval_id=r["approval_id"],
    )


_INSERT = (
    "INSERT INTO notifications (id, recipient, type, data, created_at, dedupe_key, read_at,"
    " resolved_at, session_id, approval_id) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)"
    " ON CONFLICT (dedupe_key) DO NOTHING RETURNING *"
)


async def _insert(conn: asyncpg.Connection, n: Notification) -> Notification | None:
    row = await conn.fetchrow(
        _INSERT, n.id, n.recipient, n.type, dict(n.data), n.created_at, n.dedupe_key,
        None, n.resolved_at, n.session_id, n.approval_id,
    )  # fmt: skip
    if row is None:
        return None
    await conn.execute("SELECT pg_notify($1, $2)", NOTIFICATION_CHANNEL, n.id)
    return _note(row)


class PostgresNotificationStore(_Fanout):
    def __init__(self, pool: asyncpg.Pool, dsn: str) -> None:
        super().__init__()
        self._pool = pool
        self._dsn = dsn
        self._listener: asyncpg.Connection | None = None
        self._listener_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()

    async def add(self, n: Notification) -> Notification | None:
        async with self._pool.acquire() as conn, conn.transaction():
            return await _insert(conn, n)

    async def deliver_due_reminders(
        self,
        now: float,
        approvals: ApprovalStore,  # noqa: ARG002  (the claim joins the approvals table itself)
    ) -> int:
        n = 0
        async with self._pool.acquire() as conn, conn.transaction():
            # SKIP LOCKED: a concurrent caller takes the rows we did not, never the same ones.
            rows = await conn.fetch(
                "SELECT r.approval_id, r.approver, r.remind_at, a.state, a.skill, a.gate,"
                " a.session_id FROM approval_reminders r JOIN approvals a ON a.id = r.approval_id"
                " WHERE r.remind_at <= $1 ORDER BY r.remind_at"
                # SHARE on the approval: a concurrent decide() waits, so its later resolve()
                # always sees the notification we insert here.
                " FOR UPDATE OF r SKIP LOCKED FOR SHARE OF a", now,
            )  # fmt: skip
            for r in rows:
                await conn.execute(
                    "DELETE FROM approval_reminders WHERE approval_id = $1 AND approver = $2",
                    r["approval_id"], r["approver"],
                )  # fmt: skip
                if r["state"] != ApprovalState.REQUESTED.value:
                    continue
                made = await _insert(
                    conn,
                    Notification(
                        id=new_id(),
                        recipient=r["approver"],
                        type="reminder",
                        data=reminder_data(r["skill"], r["gate"], r["remind_at"]),
                        created_at=time.time(),
                        dedupe_key=reminder_key(r["approval_id"], r["approver"], r["remind_at"]),
                        session_id=r["session_id"],
                        approval_id=r["approval_id"],
                    ),
                )
                n += made is not None
        return n

    async def list(
        self,
        viewer: str,
        recipients: Collection[str],
        *,
        unread_only: bool = False,
        include_resolved: bool = False,
    ) -> Sequence[Notification]:
        sql = (
            "SELECT n.*, r.read_at AS viewer_read_at FROM notifications n"
            " LEFT JOIN notification_reads r ON r.notification_id = n.id AND r.subject = $1"
            " WHERE n.recipient = ANY($2::text[])"
        )
        if unread_only:
            sql += " AND r.read_at IS NULL"
        if not include_resolved:
            sql += " AND n.resolved_at IS NULL"
        rows = await self._pool.fetch(sql + " ORDER BY n.ord", viewer, list(recipients))
        return [_note(r, r["viewer_read_at"]) for r in rows]

    async def mark_read(
        self, viewer: str, recipients: Collection[str], ids: Sequence[str] | None, *, at: float
    ) -> int:
        rows = await self._pool.fetch(
            "INSERT INTO notification_reads (notification_id, subject, read_at)"
            " SELECT id, $1, $2 FROM notifications"
            " WHERE recipient = ANY($3::text[]) AND ($4::text[] IS NULL OR id = ANY($4::text[]))"
            " ON CONFLICT DO NOTHING RETURNING 1",
            viewer, at, list(recipients), None if ids is None else list(ids),
        )  # fmt: skip
        return len(rows)

    async def resolve(
        self,
        *,
        approval_id: str | None = None,
        session_id: str | None = None,
        type: NotificationType | None = None,  # noqa: A002
        at: float,
    ) -> int:
        if approval_id is None and session_id is None:
            raise ValueError("resolve needs approval_id and/or session_id")
        # Each resolved row is announced like an insert (same channel, id only); the fan-out
        # re-reads it, sees resolved_at, and live feeds drop it at once.
        rows = await self._pool.fetch(
            "WITH u AS (UPDATE notifications SET resolved_at = $1 WHERE resolved_at IS NULL"
            " AND ($2::text IS NULL OR approval_id = $2)"
            " AND ($3::text IS NULL OR session_id = $3)"
            " AND ($4::text IS NULL OR type = $4) RETURNING id)"
            " SELECT pg_notify($5, id) FROM u",
            at, approval_id, session_id, type, NOTIFICATION_CHANNEL,
        )  # fmt: skip
        return len(rows)

    # -- LISTEN / fan-out ---------------------------------------------------------------

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        if not self._subs:
            return
        task = asyncio.get_running_loop().create_task(self._fan_out(payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _fan_out(self, notification_id: str) -> None:
        row = await self._pool.fetchrow(
            "SELECT * FROM notifications WHERE id = $1", notification_id
        )
        if row is not None:
            self._publish(_note(row))

    async def _ensure_listening(self) -> None:
        async with self._listener_lock:
            if self._listener is None:
                import asyncpg  # noqa: PLC0415

                conn = await asyncpg.connect(self._dsn)  # dedicated: LISTEN needs a stable conn
                await conn.add_listener(NOTIFICATION_CHANNEL, self._on_notify)
                self._listener = conn

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._listener is not None:
            await self._listener.close()
            self._listener = None


__all__ = [
    "NOTIFICATION_CHANNEL",
    "MemoryNotificationStore",
    "PostgresNotificationStore",
    "Subscription",
    "reminder_key",
]
