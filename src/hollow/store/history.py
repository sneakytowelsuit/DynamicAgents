"""HistoryStore: the append-only event history behind Dogwood policy gates
(docs/policy-dogwood.md). Memory and Postgres behave identically (tests/store/test_history.py
runs one suite over both).

Rows are written by hollow's enforcement points, never by a caller: `ts` is the server clock the
writer passes in, `fields` are operator-declared projections only. Nothing is ever updated.

`section(*key)` is the serialisation point for "append the request and decide on it": Postgres
takes `pg_advisory_xact_lock(hashtext(key0), hashtext(key1))` on one connection inside one
transaction; memory holds an asyncio lock per key. Appends and queries made through the yielded
transaction handle see each other, and the section's rows commit together when it exits.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    import asyncpg

EventKind = Literal["request", "response", "error"]


@dataclass(frozen=True)
class HistoryEvent:
    """One fact. `ordinal` is assigned by the store on append (the value passed in is ignored)."""

    ts: float  # server clock (seconds since the epoch)
    session_id: str
    principal: str  # the authenticated subject; never a client hint
    harness: str
    action: str  # full tool name, or a hollow action id ("approval", "skill:load", "tag")
    kind: EventKind
    status: str  # allowed | denied | pending | ok | error | ...
    ordinal: int = 0
    agent: str | None = None
    gate: str | None = None  # request rows belong to the gate that decided them
    tool: str | None = None  # bare tool name
    server: str | None = None
    call_key: str = ""  # args digest of the call this event is about
    fields: Mapping[str, Any] = field(default_factory=dict)  # operator-declared projections
    tags: tuple[str, ...] = ()  # derived tags (history.tags)


@runtime_checkable
class HistoryTx(Protocol):
    async def append(self, event: HistoryEvent, *, dedupe_key: str | None = None) -> HistoryEvent:
        """Insert and return the event with its ordinal. With a `dedupe_key` that already exists
        nothing is inserted and the earlier event is returned (idempotent writes)."""
        ...

    async def query(
        self,
        *,
        principal: str | None = None,
        session_id: str | None = None,
        gate: str | None = None,
        since_ts: float | None = None,
        limit: int | None = None,
    ) -> list[HistoryEvent]:
        """Matching events in ordinal order (the LAST `limit` of them when set). With `gate`,
        a request row of another gate is left out: request rows are private to their gate."""
        ...


@runtime_checkable
class HistoryStore(HistoryTx, Protocol):
    def section(self, *key: str) -> AbstractAsyncContextManager[HistoryTx]:
        """Serialise on `key` (all sections with the same key run one at a time, across
        processes for Postgres)."""
        ...

    async def prune(self, before_ts: float) -> int:
        """Delete events older than `before_ts`; returns how many."""
        ...


def _visible(e: HistoryEvent, gate: str | None) -> bool:
    return gate is None or e.kind != "request" or e.gate is None or e.gate == gate


class MemoryHistoryStore:
    def __init__(self) -> None:
        self._rows: list[HistoryEvent] = []
        self._dedupe: dict[str, HistoryEvent] = {}
        self._locks: dict[tuple[str, ...], asyncio.Lock] = {}

    async def append(self, event: HistoryEvent, *, dedupe_key: str | None = None) -> HistoryEvent:
        if dedupe_key is not None and dedupe_key in self._dedupe:
            return self._dedupe[dedupe_key]
        stored = replace(event, ordinal=len(self._rows) + 1)
        self._rows.append(stored)
        if dedupe_key is not None:
            self._dedupe[dedupe_key] = stored
        return stored

    async def query(
        self,
        *,
        principal: str | None = None,
        session_id: str | None = None,
        gate: str | None = None,
        since_ts: float | None = None,
        limit: int | None = None,
    ) -> list[HistoryEvent]:
        out = [
            e
            for e in self._rows
            if (principal is None or e.principal == principal)
            and (session_id is None or e.session_id == session_id)
            and (since_ts is None or e.ts >= since_ts)
            and _visible(e, gate)
        ]
        return out[-limit:] if limit else out

    @asynccontextmanager
    async def section(self, *key: str) -> AsyncIterator[HistoryTx]:
        lock = self._locks.setdefault(tuple(key), asyncio.Lock())
        async with lock:
            yield self

    async def prune(self, before_ts: float) -> int:
        keep = [e for e in self._rows if e.ts >= before_ts]
        n = len(self._rows) - len(keep)
        # Ordinals stay as they were (they are an order, not an index).
        self._rows = keep
        self._dedupe = {k: v for k, v in self._dedupe.items() if v.ts >= before_ts}
        return n


_COLS = (
    "ordinal, ts, session_id, principal, harness, agent, gate, action, tool, server, kind,"
    " status, call_key, fields, tags"
)


def _row(r: asyncpg.Record) -> HistoryEvent:
    fields, tags = r["fields"], r["tags"]
    return HistoryEvent(
        ordinal=r["ordinal"],
        ts=r["ts"],
        session_id=r["session_id"],
        principal=r["principal"],
        harness=r["harness"],
        agent=r["agent"],
        gate=r["gate"],
        action=r["action"],
        tool=r["tool"],
        server=r["server"],
        kind=r["kind"],
        status=r["status"],
        call_key=r["call_key"],
        fields=json.loads(fields) if isinstance(fields, str) else dict(fields),
        tags=tuple(json.loads(tags) if isinstance(tags, str) else tags),
    )


class _PgOps:
    """The SQL, over a pool or a single connection (inside a section)."""

    def __init__(self, conn: Any) -> None:
        self._c = conn

    async def append(self, event: HistoryEvent, *, dedupe_key: str | None = None) -> HistoryEvent:
        row = await self._c.fetchrow(
            "INSERT INTO history_events (ts, session_id, principal, harness, agent, gate, action,"
            " tool, server, kind, status, call_key, fields, tags, dedupe_key)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14::jsonb,$15)"
            " ON CONFLICT (dedupe_key) DO NOTHING"
            f" RETURNING {_COLS}",
            event.ts, event.session_id, event.principal, event.harness, event.agent, event.gate,
            event.action, event.tool, event.server, event.kind, event.status, event.call_key,
            json.dumps(dict(event.fields), sort_keys=True), json.dumps(list(event.tags)),
            dedupe_key,
        )  # fmt: skip
        if row is None:  # the dedupe key exists: return the earlier event
            row = await self._c.fetchrow(
                f"SELECT {_COLS} FROM history_events WHERE dedupe_key = $1", dedupe_key
            )
        assert row is not None
        return _row(row)

    async def query(
        self,
        *,
        principal: str | None = None,
        session_id: str | None = None,
        gate: str | None = None,
        since_ts: float | None = None,
        limit: int | None = None,
    ) -> list[HistoryEvent]:
        where: list[str] = []
        args: list[Any] = []

        def add(clause: str, value: Any) -> None:
            args.append(value)
            where.append(clause.format(n=len(args)))

        if principal is not None:
            add("principal = ${n}", principal)
        if session_id is not None:
            add("session_id = ${n}", session_id)
        if since_ts is not None:
            add("ts >= ${n}", since_ts)
        if gate is not None:
            add("(kind <> 'request' OR gate IS NULL OR gate = ${n})", gate)
        sql = f"SELECT {_COLS} FROM history_events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if limit:
            args.append(limit)
            inner = f"{sql} ORDER BY ordinal DESC LIMIT ${len(args)}"
            sql = f"SELECT * FROM ({inner}) t ORDER BY ordinal"
        else:
            sql += " ORDER BY ordinal"
        return [_row(r) for r in await self._c.fetch(sql, *args)]


class PostgresHistoryStore(_PgOps):
    def __init__(self, pool: asyncpg.Pool) -> None:
        super().__init__(pool)
        self._pool = pool

    @asynccontextmanager
    async def section(self, *key: str) -> AsyncIterator[HistoryTx]:
        parts: Sequence[str] = (*key, "") if len(key) == 1 else key
        async with self._pool.acquire() as conn, conn.transaction():
            # The transaction-level lock is released at commit/rollback, so the appends made
            # inside the section are visible to the next holder as soon as it gets the lock.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                parts[0], "\x1f".join(parts[1:]),
            )  # fmt: skip
            yield _PgOps(conn)  # type: ignore[misc]

    async def prune(self, before_ts: float) -> int:
        tag = await self._pool.execute("DELETE FROM history_events WHERE ts < $1", before_ts)
        return int(tag.rsplit(" ", 1)[-1])
