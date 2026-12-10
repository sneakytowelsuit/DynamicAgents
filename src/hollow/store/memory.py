"""In-memory implementations of the durable-state interfaces (tests, REPL, single process).

Everything is asyncio-safe by construction: state is only touched from the event loop and no
method awaits between a check and its update, except where an explicit lock/condition is used.
Behaviour mirrors the Postgres stores (see tests/store) so tests can swap one for the other.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.types import (
    AuditRecord,
    HollowEvent,
    OutboxMessage,
    SessionRecord,
    StandingApproval,
    StoredEvent,
)

__all__ = [
    "MemoryAuditLog",
    "InMemoryApprovalStore",
    "MemoryApprovalStore",
    "MemoryEventLog",
    "MemoryOutbox",
    "MemorySessionLease",
    "MemorySessionStore",
    "MemoryStandingApprovalStore",
    "MemoryTranscriptStore",
]


# Core's store now implements the full protocol (incl. expire_due); kept as an alias.
MemoryApprovalStore = InMemoryApprovalStore


class MemorySessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self._requests: set[tuple[str, str]] = set()

    async def create(self, record: SessionRecord) -> SessionRecord:
        return self._sessions.setdefault(record.id, record)  # idempotent: first write wins

    async def get(self, session_id: str) -> SessionRecord | None:
        return self._sessions.get(session_id)

    async def list_for_owner(self, subject: str) -> Sequence[SessionRecord]:
        found = [r for r in self._sessions.values() if r.owner.subject == subject]
        return sorted(found, key=lambda r: r.created_at)

    async def set_harness(self, session_id: str, key: str, value: Any) -> None:
        rec = self._sessions.get(session_id)
        if rec is None:
            raise KeyError(f"unknown session {session_id!r}")
        self._sessions[session_id] = replace(rec, harness={**rec.harness, key: value})

    async def claim_request(self, session_id: str, request_id: str) -> bool:
        k = (session_id, request_id)
        if k in self._requests:
            return False
        self._requests.add(k)
        return True


class MemoryEventLog:
    def __init__(self) -> None:
        self._events: dict[str, list[StoredEvent]] = {}  # seq == index + 1
        self._cond = asyncio.Condition()

    async def append(self, event: HollowEvent) -> StoredEvent:
        async with self._cond:
            log = self._events.setdefault(event.session_id, [])
            stored = StoredEvent(seq=len(log) + 1, ts=time.time(), event=event)
            log.append(stored)
            self._cond.notify_all()  # wake every tail(); each re-checks its own session
            return stored

    async def since(
        self, session_id: str, after_seq: int = 0, limit: int | None = None
    ) -> Sequence[StoredEvent]:
        rows = self._events.get(session_id, [])[after_seq:]
        return list(rows if limit is None else rows[:limit])

    async def tail(self, session_id: str, after_seq: int = 0) -> AsyncIterator[StoredEvent]:
        cursor = after_seq
        while True:
            async with self._cond:
                # Replay-then-follow is one loop: if rows exist past the cursor this returns
                # immediately (replay); otherwise it sleeps until an append notifies us.
                await self._cond.wait_for(
                    lambda c=cursor: len(self._events.get(session_id, ())) > c
                )
                batch = self._events[session_id][cursor:]
            for stored in batch:
                yield stored
                cursor = stored.seq


class MemoryTranscriptStore:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        self._uuids: dict[tuple[str, str], set[str]] = {}

    async def append(self, session_id: str, key: str, entries: Sequence[Mapping[str, Any]]) -> None:
        k = (session_id, key)
        seen = self._uuids.setdefault(k, set())
        rows = self._entries.setdefault(k, [])
        for entry in entries:
            u = entry.get("uuid")
            if u is not None:
                if u in seen:
                    continue
                seen.add(u)
            rows.append(json.loads(json.dumps(entry)))  # detach + same JSON rules as Postgres

    async def load(self, session_id: str, key: str) -> Sequence[Mapping[str, Any]] | None:
        rows = self._entries.get((session_id, key))
        return list(rows) if rows else None


class MemorySessionLease:
    def __init__(self) -> None:
        self._held: dict[str, tuple[str, float]] = {}  # session -> (holder, monotonic expiry)

    async def acquire(self, session_id: str, holder: str, ttl_s: float) -> bool:
        now = time.monotonic()
        cur = self._held.get(session_id)
        if cur is not None and cur[0] != holder and cur[1] > now:
            return False
        self._held[session_id] = (holder, now + ttl_s)  # same holder: renews
        return True

    async def release(self, session_id: str, holder: str) -> None:
        cur = self._held.get(session_id)
        if cur is not None and cur[0] == holder:
            del self._held[session_id]


class MemoryOutbox:
    """`attempts` on a claimed message counts deliveries including this one (1 on the first)."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}
        self._dedupe: dict[str, str] = {}

    async def enqueue(
        self,
        topic: str,
        key: str,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str,
        not_before: float | None = None,
    ) -> None:
        if dedupe_key in self._dedupe:
            return
        body = json.loads(json.dumps(payload))  # TypeError for non-JSON, like the jsonb column
        mid = uuid.uuid4().hex
        self._dedupe[dedupe_key] = mid
        self._rows[mid] = {
            "id": mid, "topic": topic, "key": key, "payload": body, "attempts": 0,
            "visible_at": (
                0.0 if not_before is None
                else time.monotonic() + max(0.0, not_before - time.time())
            ),
            "done": False, "seq": len(self._rows), "dedupe_key": dedupe_key,
        }  # fmt: skip

    def _discard(self, dedupe_key: str) -> None:
        """Undo an enqueue (used by the emulated transaction in Stores.decide_and_enqueue)."""
        mid = self._dedupe.pop(dedupe_key, None)
        if mid is not None:
            self._rows.pop(mid, None)

    async def claim(self, topic: str, limit: int, lease_s: float) -> Sequence[OutboxMessage]:
        now = time.monotonic()
        ready = sorted(
            (r for r in self._rows.values()
             if r["topic"] == topic and not r["done"] and r["visible_at"] <= now),
            key=lambda r: r["seq"],
        )[:limit]  # fmt: skip
        out = []
        for r in ready:
            r["visible_at"] = now + lease_s  # visibility timeout: invisible until it lapses
            r["attempts"] += 1
            out.append(OutboxMessage(r["id"], r["topic"], r["key"], r["payload"], r["attempts"]))
        return out

    async def complete(self, message_id: str) -> None:
        if message_id in self._rows:
            self._rows[message_id]["done"] = True

    async def retry_later(self, message_id: str, error: str, delay_s: float) -> None:
        r = self._rows.get(message_id)
        if r is not None:
            r["visible_at"] = time.monotonic() + delay_s
            r["last_error"] = error


class MemoryAuditLog:
    """Append-only; `query` returns oldest-first by ts (insertion order breaks ties). `limit`
    keeps the NEWEST `limit` matches (still returned oldest-first), same as Postgres."""

    def __init__(self) -> None:
        self._rows: list[AuditRecord] = []

    async def append(self, record: AuditRecord) -> None:
        if any(r.id == record.id for r in self._rows):
            raise ValueError(f"duplicate audit id {record.id!r}")
        self._rows.append(record)

    async def query(
        self,
        *,
        session_id: str | None = None,
        requester: str | None = None,
        since: float | None = None,
        limit: int = 100,
    ) -> Sequence[AuditRecord]:
        found = [
            r
            for r in self._rows
            if (session_id is None or r.session_id == session_id)
            and (requester is None or r.requester == requester)
            and (since is None or r.ts >= since)
        ]
        found = sorted(found, key=lambda r: r.ts)  # stable: insertion order breaks ties
        return found[-limit:] if limit > 0 else []


class MemoryStandingApprovalStore:
    def __init__(self) -> None:
        self._rows: dict[str, StandingApproval] = {}

    async def create(self, standing: StandingApproval) -> StandingApproval:
        return self._rows.setdefault(standing.id, standing)

    async def get(self, standing_id: str) -> StandingApproval | None:
        return self._rows.get(standing_id)

    async def find_active(
        self, *, requester: str, gate: str, skill: str | None, now: float
    ) -> StandingApproval | None:
        match = [
            s
            for s in self._rows.values()
            if s.requester == requester
            and s.gate == gate
            and s.active(now)
            and (s.skill is None or s.skill == skill)
        ]
        # most specific first (skill-scoped before gate-wide), then the longest-lived
        match.sort(key=lambda s: (s.skill is None, -s.ends_at))
        return match[0] if match else None

    async def list(
        self, *, created_by: str | None = None, active_at: float | None = None
    ) -> Sequence[StandingApproval]:
        return [
            s
            for s in self._rows.values()
            if (created_by is None or s.created_by == created_by)
            and (active_at is None or s.active(active_at))
        ]

    async def revoke(self, standing_id: str, *, by: str, at: float) -> StandingApproval:
        cur = self._rows.get(standing_id)
        if cur is None:
            raise KeyError(f"unknown standing approval {standing_id!r}")
        if cur.revoked_at is not None:
            return cur  # idempotent: first revocation wins
        self._rows[standing_id] = replace(cur, revoked_at=at, revoked_by=by)
        return self._rows[standing_id]
