"""asyncpg implementations of the durable-state interfaces in hollow.core.types.

One `asyncpg.Pool` is shared by all stores. jsonb columns are (de)serialised transparently by a
codec installed on every pooled connection (see `create_pool`), so SQL takes/returns Python
objects. Time columns that the core types expose as epoch floats are `double precision`; the
lease/outbox timing uses the DATABASE clock (`now()`) so processes with skewed clocks agree.

Why a lease ROW and not pg advisory locks: a session advisory lock is bound to one connection,
so holding it would pin a pooled connection for the whole turn, and it only frees when that
connection dies. A row with `expires_at` works through any connection, survives pool recycling,
can be renewed (same holder re-acquires), and a crashed holder simply stops renewing, so the
lease lapses after its TTL on its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Literal

import asyncpg

from hollow.core.types import (
    Approval,
    ApprovalKind,
    ApprovalState,
    ApproverPolicy,
    AuditRecord,
    HollowEvent,
    IdentityMode,
    OutboxMessage,
    SessionRecord,
    StandingApproval,
    StoredEvent,
)
from hollow.store._codec import (
    approvers_from_json,
    approvers_to_json,
    dumps,
    policy_from_json,
    policy_to_json,
    principal_from_json,
    principal_to_json,
)

EVENT_CHANNEL = "hollow_events"  # NOTIFY payload = session id (a wake-up hint, not the data)


async def _init_conn(conn: asyncpg.Connection) -> None:
    for typ in ("jsonb", "json"):
        await conn.set_type_codec(
            typ, encoder=dumps, decoder=json.loads, schema="pg_catalog", format="text"
        )


async def create_pool(dsn: str, **kwargs: Any) -> asyncpg.Pool:
    kwargs.setdefault("min_size", 1)
    kwargs.setdefault("max_size", 10)
    return await asyncpg.create_pool(dsn, init=_init_conn, **kwargs)


def _plain(v: Mapping[str, Any] | None) -> dict[str, Any] | None:
    return dict(v) if v is not None else None


# --------------------------------------------------------------------------- sessions


class PostgresSessionStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @staticmethod
    def _record(r: asyncpg.Record) -> SessionRecord:
        return SessionRecord(
            id=r["id"],
            owner=principal_from_json(r["owner"]),
            title=r["title"],
            created_at=r["created_at"],
            policy=policy_from_json(r["policy"]),
            harness=r["harness"],
        )

    async def create(self, record: SessionRecord) -> SessionRecord:
        await self._pool.execute(
            "INSERT INTO sessions (id, owner, owner_subject, title, created_at, policy, harness)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (id) DO NOTHING",
            record.id, principal_to_json(record.owner), record.owner.subject, record.title,
            record.created_at, policy_to_json(record.policy), dict(record.harness),
        )  # fmt: skip
        stored = await self.get(record.id)
        assert stored is not None
        return stored  # idempotent: the first writer's row wins

    async def get(self, session_id: str) -> SessionRecord | None:
        r = await self._pool.fetchrow("SELECT * FROM sessions WHERE id = $1", session_id)
        return self._record(r) if r else None

    async def list_for_owner(self, subject: str) -> Sequence[SessionRecord]:
        rows = await self._pool.fetch(
            "SELECT * FROM sessions WHERE owner_subject = $1 ORDER BY created_at, id", subject
        )
        return [self._record(r) for r in rows]

    async def set_harness(self, session_id: str, key: str, value: Any) -> None:
        # jsonb_set needs a jsonb value; the codec encodes the Python value for us.
        tag = await self._pool.execute(
            "UPDATE sessions SET harness = jsonb_set(harness, ARRAY[$2::text], $3::jsonb)"
            " WHERE id = $1", session_id, key, value,
        )  # fmt: skip
        if tag == "UPDATE 0":
            raise KeyError(f"unknown session {session_id!r}")

    async def claim_request(self, session_id: str, request_id: str) -> bool:
        tag = await self._pool.execute(
            "INSERT INTO session_requests (session_id, request_id) VALUES ($1,$2)"
            " ON CONFLICT DO NOTHING", session_id, request_id,
        )  # fmt: skip
        return tag == "INSERT 0 1"


# --------------------------------------------------------------------------- events


class PostgresEventLog:
    """Per-session seq comes from a counter row (see migrations/0001_init.sql); each append also
    `pg_notify`s in the SAME transaction, so listeners are woken exactly when rows commit.

    tail() = LISTEN (registered BEFORE the first query) + re-query from a cursor. A notification
    is only a hint; the data always comes from `since(cursor)`, so an event committed between
    the replay query and the wait is picked up (the hint arrived and set our flag). A slow poll
    (`poll_s`) backs this up if the listener connection ever drops a notification."""

    def __init__(self, pool: asyncpg.Pool, dsn: str, poll_s: float = 2.0) -> None:
        self._pool = pool
        self._dsn = dsn
        self._poll_s = poll_s
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._listener: asyncpg.Connection | None = None
        self._listener_lock = asyncio.Lock()

    async def append(self, event: HollowEvent) -> StoredEvent:
        ts = time.time()
        async with self._pool.acquire() as conn, conn.transaction():
            seq = await conn.fetchval(
                "INSERT INTO event_counters (session_id, last_seq) VALUES ($1, 1)"
                " ON CONFLICT (session_id) DO UPDATE SET last_seq = event_counters.last_seq + 1"
                " RETURNING last_seq", event.session_id,
            )  # fmt: skip
            await conn.execute(
                "INSERT INTO events (session_id, seq, ts, type, request_id, data)"
                " VALUES ($1,$2,$3,$4,$5,$6)",
                event.session_id, seq, ts, event.type, event.request_id, dict(event.data),
            )  # fmt: skip
            await conn.execute("SELECT pg_notify($1, $2)", EVENT_CHANNEL, event.session_id)
        return StoredEvent(seq=seq, ts=ts, event=event)

    async def since(
        self, session_id: str, after_seq: int = 0, limit: int | None = None
    ) -> Sequence[StoredEvent]:
        rows = await self._pool.fetch(
            "SELECT * FROM events WHERE session_id = $1 AND seq > $2 ORDER BY seq LIMIT $3",
            session_id, after_seq, limit,
        )  # fmt: skip
        return [
            StoredEvent(
                seq=r["seq"],
                ts=r["ts"],
                event=HollowEvent(
                    type=r["type"], session_id=r["session_id"],
                    request_id=r["request_id"], data=r["data"],
                ),
            )
            for r in rows
        ]  # fmt: skip

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        for ev in self._waiters.get(payload, ()):
            ev.set()

    async def _ensure_listener(self) -> None:
        async with self._listener_lock:
            if self._listener is None:
                conn = await asyncpg.connect(self._dsn)  # dedicated: LISTEN needs a stable conn
                await conn.add_listener(EVENT_CHANNEL, self._on_notify)
                self._listener = conn

    async def tail(self, session_id: str, after_seq: int = 0) -> AsyncIterator[StoredEvent]:
        await self._ensure_listener()
        wake = asyncio.Event()
        self._waiters.setdefault(session_id, set()).add(wake)
        try:
            cursor = after_seq
            while True:
                wake.clear()  # clear BEFORE querying: a notify during the query re-sets it
                batch = await self.since(session_id, cursor, limit=500)
                for stored in batch:
                    yield stored
                    cursor = stored.seq
                if len(batch) == 500:
                    continue  # more backlog, no need to wait
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), self._poll_s)
        finally:
            waiters = self._waiters.get(session_id)
            if waiters is not None:
                waiters.discard(wake)
                if not waiters:
                    del self._waiters[session_id]

    async def aclose(self) -> None:
        if self._listener is not None:
            await self._listener.close()
            self._listener = None


# --------------------------------------------------------------------------- approvals


def _approval(r: asyncpg.Record) -> Approval:
    return Approval(
        id=r["id"],
        session_id=r["session_id"],
        skill=r["skill"],
        gate=r["gate"],
        reason=r["reason"],
        requested_by=r["requested_by"],
        approvers=approvers_from_json(r["approvers"]),
        state=ApprovalState(r["state"]),
        decided_by=r["decided_by"],
        note=r["note"],
        skill_digest=r["skill_digest"],
        created_at=r["created_at"],
        expires_at=r["expires_at"],
        decision_deadline=r["decision_deadline"],
        effective_at=r["effective_at"],
        supersedes=r["supersedes"],
        justification=r["justification"],
        via_standing=r["via_standing"],
        summary=r["summary"],
        summary_source=r["summary_source"],
        shared=r["shared"],
        kind=r["kind"],
        tool=r["tool"],
        args_digest=r["args_digest"],
        consumed_at=r["consumed_at"],
        call_details=r["call_details"],
        args=r["args"],
    )


async def decide_in(
    conn: asyncpg.Connection,
    approval_id: str,
    *,
    granted: bool,
    decided_by: str,
    note: str | None,
    effective_at: float | None = None,
    expires_at: float | None = None,
    via_standing: str | None = None,
) -> Approval:
    """The decide statement on a caller-supplied connection, so it can share a transaction
    with an outbox insert (see PostgresStores.decide_and_enqueue)."""
    row = await conn.fetchrow(
        "UPDATE approvals SET state = $2, decided_by = $3, note = $4, decided_at = $5,"
        " effective_at = $6, expires_at = coalesce($7, expires_at), via_standing = $8"
        " WHERE id = $1 AND state = 'requested' RETURNING *",
        approval_id, "granted" if granted else "rejected", decided_by, note, time.time(),
        effective_at, expires_at, via_standing,
    )  # fmt: skip
    if row is not None:
        return _approval(row)
    current = await conn.fetchval("SELECT state FROM approvals WHERE id = $1", approval_id)
    if current is None:
        raise KeyError(f"unknown approval {approval_id!r}")
    raise ValueError(f"approval {approval_id} already {current}")


class PostgresApprovalStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def request(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        reason: str,
        requested_by: str,
        approvers: ApproverPolicy | None = None,
        skill_digest: str | None = None,
        expires_at: float | None = None,
        decision_deadline: float | None = None,
        supersedes: str | None = None,
        justification: str | None = None,
        summary: str | None = None,
        summary_source: Literal["model", "requester", "template"] | None = None,
        shared: bool = True,
        kind: ApprovalKind = "gate",
        tool: str | None = None,
        args_digest: str | None = None,
        call_details: Mapping[str, Any] | None = None,
        args: Mapping[str, Any] | None = None,
    ) -> Approval:
        # The partial unique index approvals_one_open_idx enforces "one open request per
        # (session, skill, gate, tool, args)"; ON CONFLICT DO NOTHING + re-select makes this
        # idempotent.
        for _ in range(5):
            await self._pool.execute(
                "INSERT INTO approvals (id, session_id, skill, gate, reason, requested_by,"
                " approvers, skill_digest, created_at, expires_at, decision_deadline,"
                " supersedes, justification, summary, summary_source, shared, kind, tool,"
                " args_digest, call_details, args)"
                " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,"
                " $21)"
                " ON CONFLICT DO NOTHING",
                uuid.uuid4().hex, session_id, skill, gate, reason, requested_by,
                approvers_to_json(approvers or ApproverPolicy()), skill_digest, time.time(),
                expires_at, decision_deadline, supersedes, justification, summary,
                summary_source, shared, kind, tool, args_digest,
                dict(call_details) if call_details is not None else None,
                _plain(args),
            )  # fmt: skip
            row = await self._pool.fetchrow(
                "SELECT * FROM approvals WHERE session_id = $1 AND skill IS NOT DISTINCT FROM $2"
                " AND gate = $3 AND tool IS NOT DISTINCT FROM $4"
                " AND args_digest IS NOT DISTINCT FROM $5 AND state = 'requested'",
                session_id, skill, gate, tool, args_digest,
            )  # fmt: skip
            if row is not None:
                return _approval(row)
            # Someone decided it between our insert and select: loop and open a fresh one.
        raise RuntimeError("could not open an approval (contention)")

    async def get(self, approval_id: str) -> Approval | None:
        r = await self._pool.fetchrow("SELECT * FROM approvals WHERE id = $1", approval_id)
        return _approval(r) if r else None

    async def find(
        self,
        *,
        session_id: str,
        skill: str | None,
        gate: str,
        tool: str | None = None,
        args_digest: str | None = None,
    ) -> Approval | None:
        r = await self._pool.fetchrow(
            "SELECT * FROM approvals WHERE session_id = $1 AND skill IS NOT DISTINCT FROM $2"
            " AND gate = $3 AND tool IS NOT DISTINCT FROM $4"
            " AND args_digest IS NOT DISTINCT FROM $5 ORDER BY ord DESC LIMIT 1",
            session_id, skill, gate, tool, args_digest,
        )  # fmt: skip
        return _approval(r) if r else None

    async def consume(self, approval_id: str, *, at: float) -> Approval:
        row = await self._pool.fetchrow(
            "UPDATE approvals SET consumed_at = $2 WHERE id = $1 AND state = 'granted'"
            " AND consumed_at IS NULL RETURNING *", approval_id, at,
        )  # fmt: skip
        if row is not None:
            return _approval(row)
        if await self._pool.fetchval("SELECT 1 FROM approvals WHERE id = $1", approval_id) is None:
            raise KeyError(f"unknown approval {approval_id!r}")
        raise ValueError(f"approval {approval_id} is not an unused grant")

    async def decide(
        self,
        approval_id: str,
        *,
        granted: bool,
        decided_by: str,
        note: str | None = None,
        effective_at: float | None = None,
        expires_at: float | None = None,
        via_standing: str | None = None,
    ) -> Approval:
        async with self._pool.acquire() as conn:
            return await decide_in(
                conn, approval_id, granted=granted, decided_by=decided_by, note=note,
                effective_at=effective_at, expires_at=expires_at, via_standing=via_standing,
            )  # fmt: skip

    async def _requested_or_raise(self, approval_id: str, row: asyncpg.Record | None) -> Approval:
        if row is not None:
            return _approval(row)
        current = await self._pool.fetchval(
            "SELECT state FROM approvals WHERE id = $1", approval_id
        )
        if current is None:
            raise KeyError(f"unknown approval {approval_id!r}")
        raise ValueError(f"approval {approval_id} already {current}")

    async def update_summary(
        self,
        approval_id: str,
        *,
        summary: str,
        source: Literal["model", "requester", "template"],
        shared: bool,
    ) -> Approval:
        row = await self._pool.fetchrow(
            "UPDATE approvals SET summary = $2, summary_source = $3, shared = $4"
            " WHERE id = $1 AND state = 'requested' RETURNING *",
            approval_id, summary, source, shared,
        )  # fmt: skip
        return await self._requested_or_raise(approval_id, row)

    async def extend_deadline(self, approval_id: str, *, deadline: float, by: str) -> Approval:
        row = await self._pool.fetchrow(
            "UPDATE approvals SET decision_deadline = $2, deadline_extended_by = $3"
            " WHERE id = $1 AND state = 'requested'"
            " AND (coalesce(decision_deadline, expires_at) IS NULL"
            "      OR $2 > coalesce(decision_deadline, expires_at)) RETURNING *",
            approval_id, deadline, by,
        )  # fmt: skip
        if row is None:
            cur = await self.get(approval_id)
            if cur is not None and cur.state is ApprovalState.REQUESTED:
                raise ValueError("the new deadline must be later than the current one")
        return await self._requested_or_raise(approval_id, row)

    async def set_reminder(self, approval_id: str, *, approver: str, remind_at: float) -> None:
        if await self._pool.fetchval("SELECT 1 FROM approvals WHERE id = $1", approval_id) is None:
            raise KeyError(f"unknown approval {approval_id!r}")
        await self._pool.execute(
            "INSERT INTO approval_reminders (approval_id, approver, remind_at) VALUES ($1,$2,$3)"
            " ON CONFLICT (approval_id, approver) DO UPDATE SET remind_at = EXCLUDED.remind_at",
            approval_id, approver, remind_at,
        )  # fmt: skip

    async def due_reminders(self, now: float) -> Sequence[tuple[str, str, float]]:
        rows = await self._pool.fetch(
            "DELETE FROM approval_reminders WHERE remind_at <= $1"
            " RETURNING approval_id, approver, remind_at", now,
        )  # fmt: skip
        return sorted(((r[0], r[1], r[2]) for r in rows), key=lambda r: r[2])

    async def list_reminders(self, approver: str) -> dict[str, float]:
        rows = await self._pool.fetch(
            "SELECT approval_id, remind_at FROM approval_reminders WHERE approver = $1", approver
        )
        return {r[0]: r[1] for r in rows}

    async def list_for_session(self, session_id: str) -> Sequence[Approval]:
        rows = await self._pool.fetch(
            "SELECT * FROM approvals WHERE session_id = $1 ORDER BY ord", session_id
        )
        return [_approval(r) for r in rows]

    async def list_pending(self) -> Sequence[Approval]:
        rows = await self._pool.fetch(
            "SELECT * FROM approvals WHERE state = 'requested' ORDER BY ord"
        )
        return [_approval(r) for r in rows]

    async def expire_due(self, now: float) -> Sequence[Approval]:
        rows = await self._pool.fetch(
            "UPDATE approvals SET state = 'expired', decided_at = $1"
            " WHERE state = 'requested'"
            " AND coalesce(decision_deadline, expires_at) IS NOT NULL"
            " AND coalesce(decision_deadline, expires_at) <= $1 RETURNING *", now,
        )  # fmt: skip
        return sorted((_approval(r) for r in rows), key=lambda a: a.created_at or 0.0)

    async def wait(
        self,
        approval_id: str,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Approval:
        """Poll until decided/expired or `timeout`; returns the current state either way."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            a = await self.get(approval_id)
            if a is None:
                raise KeyError(f"unknown approval {approval_id!r}")
            if a.state is not ApprovalState.REQUESTED:
                return a
            if deadline is not None and time.monotonic() >= deadline:
                return a
            await asyncio.sleep(0.1)


# --------------------------------------------------------------------------- transcripts


class PostgresTranscriptStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def append(self, session_id: str, key: str, entries: Sequence[Mapping[str, Any]]) -> None:
        if not entries:
            return
        async with self._pool.acquire() as conn, conn.transaction():
            # Serialise appenders per (session, key) so row ids follow call order.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{session_id}|{key}"
            )
            for e in entries:
                u = e.get("uuid")
                await conn.execute(
                    "INSERT INTO transcript_entries (session_id, key, uuid, entry)"
                    " VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                    session_id, key, str(u) if u is not None else None, dict(e),
                )  # fmt: skip

    async def load(self, session_id: str, key: str) -> Sequence[Mapping[str, Any]] | None:
        rows = await self._pool.fetch(
            "SELECT entry FROM transcript_entries WHERE session_id = $1 AND key = $2 ORDER BY id",
            session_id, key,
        )  # fmt: skip
        return [r["entry"] for r in rows] or None


# --------------------------------------------------------------------------- lease


class PostgresSessionLease:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def acquire(self, session_id: str, holder: str, ttl_s: float) -> bool:
        # Insert, or take over if expired / already ours (renewal). The WHERE on the DO UPDATE
        # makes the whole thing one atomic statement: RETURNING yields a row only if we won.
        won = await self._pool.fetchval(
            "INSERT INTO session_leases AS l (session_id, holder, expires_at)"
            " VALUES ($1, $2, now() + make_interval(secs => $3))"
            " ON CONFLICT (session_id) DO UPDATE"
            "   SET holder = EXCLUDED.holder, expires_at = EXCLUDED.expires_at"
            "   WHERE l.expires_at <= now() OR l.holder = EXCLUDED.holder"
            " RETURNING 1", session_id, holder, float(ttl_s),
        )  # fmt: skip
        return won is not None

    async def release(self, session_id: str, holder: str) -> None:
        await self._pool.execute(
            "DELETE FROM session_leases WHERE session_id = $1 AND holder = $2", session_id, holder
        )


# --------------------------------------------------------------------------- outbox


async def enqueue_in(
    conn: asyncpg.Connection,
    topic: str,
    key: str,
    payload: Mapping[str, Any],
    dedupe_key: str,
    not_before: float | None = None,
) -> None:
    dumps(payload)  # fail with a plain TypeError (like the memory outbox), not asyncpg's DataError
    # visible_at gates claim(): a delayed message is simply invisible until not_before.
    await conn.execute(
        "INSERT INTO outbox (id, topic, key, payload, dedupe_key, not_before, visible_at)"
        " VALUES ($1,$2,$3,$4,$5,$6::double precision,"
        " CASE WHEN $6::double precision IS NULL THEN now()"
        "      ELSE to_timestamp($6::double precision) END)"
        " ON CONFLICT (dedupe_key) DO NOTHING",
        uuid.uuid4().hex, topic, key, dict(payload), dedupe_key, not_before,
    )  # fmt: skip


class PostgresOutbox:
    """`attempts` on a claimed message counts deliveries including this one (1 on the first)."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def enqueue(
        self,
        topic: str,
        key: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        not_before: float | None = None,
    ) -> None:
        async with self._pool.acquire() as conn:
            await enqueue_in(conn, topic, key, payload, dedupe_key, not_before)

    async def claim(self, topic: str, limit: int, lease_s: float) -> Sequence[OutboxMessage]:
        # FOR UPDATE SKIP LOCKED: concurrent claimers skip rows another claimer has locked
        # instead of blocking on them, so two workers never get the same message. The UPDATE in
        # the same statement then pushes visible_at out by `lease_s` (visibility timeout): once
        # the lock is released at commit the row is still hidden until the lease lapses, and a
        # worker that crashes before complete() simply lets it reappear.
        rows = await self._pool.fetch(
            "WITH c AS (SELECT id FROM outbox WHERE topic = $1 AND done_at IS NULL"
            "           AND visible_at <= now() ORDER BY created_at, id"
            "           LIMIT $2 FOR UPDATE SKIP LOCKED)"
            " UPDATE outbox o SET attempts = o.attempts + 1,"
            "   visible_at = now() + make_interval(secs => $3)"
            " FROM c WHERE o.id = c.id RETURNING o.*", topic, limit, float(lease_s),
        )  # fmt: skip
        rows = sorted(rows, key=lambda r: (r["created_at"], r["id"]))
        return [
            OutboxMessage(r["id"], r["topic"], r["key"], r["payload"], r["attempts"]) for r in rows
        ]

    async def complete(self, message_id: str) -> None:
        await self._pool.execute("UPDATE outbox SET done_at = now() WHERE id = $1", message_id)

    async def retry_later(self, message_id: str, error: str, delay_s: float) -> None:
        await self._pool.execute(
            "UPDATE outbox SET visible_at = now() + make_interval(secs => $2), last_error = $3"
            " WHERE id = $1", message_id, float(delay_s), error,
        )  # fmt: skip


# --------------------------------------------------------------------------- audit

_AUDIT_COLS = (
    "id, ts, session_id, request_id, server, tool, skill, requester, acting_as, actor,"
    " identity_mode, approval_ids, approvers, token_jti, outcome, problem, args_digest,"
    " duration_ms"
)


class PostgresAuditLog:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @staticmethod
    def _record(r: asyncpg.Record) -> AuditRecord:
        return AuditRecord(
            id=r["id"],
            ts=r["ts"],
            session_id=r["session_id"],
            request_id=r["request_id"],
            server=r["server"],
            tool=r["tool"],
            skill=r["skill"],
            requester=r["requester"],
            acting_as=r["acting_as"],
            actor=r["actor"],
            identity_mode=IdentityMode(r["identity_mode"]) if r["identity_mode"] else None,
            approval_ids=tuple(r["approval_ids"]),
            approvers=tuple(r["approvers"]),
            token_jti=r["token_jti"],
            outcome=r["outcome"],
            problem=r["problem"],
            args_digest=r["args_digest"],
            duration_ms=r["duration_ms"],
        )

    async def append(self, record: AuditRecord) -> None:
        await self._pool.execute(
            f"INSERT INTO audit ({_AUDIT_COLS}) VALUES"  # noqa: S608 (constant column list)
            " ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)",
            record.id, record.ts, record.session_id, record.request_id, record.server,
            record.tool, record.skill, record.requester, record.acting_as, record.actor,
            record.identity_mode.value if record.identity_mode else None,
            list(record.approval_ids), list(record.approvers), record.token_jti,
            record.outcome, record.problem, record.args_digest, record.duration_ms,
        )  # fmt: skip

    async def query(
        self,
        *,
        session_id: str | None = None,
        requester: str | None = None,
        since: float | None = None,
        limit: int = 100,
    ) -> Sequence[AuditRecord]:
        if limit <= 0:
            return []
        # NEWEST `limit` matches, returned oldest-first (matches MemoryAuditLog).
        rows = await self._pool.fetch(
            f"SELECT {_AUDIT_COLS}, ord FROM audit"  # noqa: S608 (constant column list)
            " WHERE ($1::text IS NULL OR session_id = $1)"
            "   AND ($2::text IS NULL OR requester = $2)"
            "   AND ($3::double precision IS NULL OR ts >= $3)"
            " ORDER BY ts DESC, ord DESC LIMIT $4",
            session_id, requester, since, limit,
        )  # fmt: skip
        return [self._record(r) for r in reversed(rows)]


# --------------------------------------------------------------------------- standing approvals


def _standing(r: asyncpg.Record) -> StandingApproval:
    return StandingApproval(
        id=r["id"], requester=r["requester"], gate=r["gate"], skill=r["skill"],
        created_by=r["created_by"], starts_at=r["starts_at"], ends_at=r["ends_at"],
        note=r["note"], revoked_at=r["revoked_at"], revoked_by=r["revoked_by"],
    )  # fmt: skip


class PostgresStandingApprovalStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create(self, standing: StandingApproval) -> StandingApproval:
        await self._pool.execute(
            "INSERT INTO standing_approvals (id, requester, gate, skill, created_by, starts_at,"
            " ends_at, note, revoked_at, revoked_by) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)"
            " ON CONFLICT (id) DO NOTHING",
            standing.id, standing.requester, standing.gate, standing.skill, standing.created_by,
            standing.starts_at, standing.ends_at, standing.note, standing.revoked_at,
            standing.revoked_by,
        )  # fmt: skip
        got = await self.get(standing.id)
        assert got is not None
        return got

    async def get(self, standing_id: str) -> StandingApproval | None:
        r = await self._pool.fetchrow("SELECT * FROM standing_approvals WHERE id = $1", standing_id)
        return _standing(r) if r else None

    async def find_active(
        self, *, requester: str, gate: str, skill: str | None, now: float
    ) -> StandingApproval | None:
        r = await self._pool.fetchrow(
            "SELECT * FROM standing_approvals WHERE requester = $1 AND gate = $2"
            " AND revoked_at IS NULL AND starts_at <= $4 AND $4 < ends_at"
            " AND (skill IS NULL OR skill = $3)"
            " ORDER BY (skill IS NULL), ends_at DESC, ord LIMIT 1",
            requester, gate, skill, now,
        )  # fmt: skip
        return _standing(r) if r else None

    async def list(
        self, *, created_by: str | None = None, active_at: float | None = None
    ) -> Sequence[StandingApproval]:
        rows = await self._pool.fetch(
            "SELECT * FROM standing_approvals WHERE ($1::text IS NULL OR created_by = $1)"
            " AND ($2::double precision IS NULL OR (revoked_at IS NULL AND starts_at <= $2"
            "      AND $2 < ends_at)) ORDER BY ord",
            created_by, active_at,
        )  # fmt: skip
        return [_standing(r) for r in rows]

    async def revoke(self, standing_id: str, *, by: str, at: float) -> StandingApproval:
        await self._pool.execute(
            "UPDATE standing_approvals SET revoked_at = $2, revoked_by = $3"
            " WHERE id = $1 AND revoked_at IS NULL", standing_id, at, by,
        )  # fmt: skip
        got = await self.get(standing_id)
        if got is None:
            raise KeyError(f"unknown standing approval {standing_id!r}")
        return got
