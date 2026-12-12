"""LedgerStore (hollow.core.types): the durable session ledger. Memory and Postgres behave
identically (tests/store/test_ledger_tasks.py runs one suite over both)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import asyncpg

from hollow.core.types import LedgerEntry


class MemoryLedgerStore:
    def __init__(self) -> None:
        self._rows: dict[str, dict[str, tuple[str, LedgerEntry]]] = {}
        self._lock = asyncio.Lock()

    async def load(self, session_id: str) -> Sequence[LedgerEntry]:
        async with self._lock:
            rows = list(self._rows.get(session_id, {}).values())
        return sorted((e for _, e in rows), key=lambda e: (e.loaded_at, e.skill))

    async def record(self, session_id: str, owner: str, entry: LedgerEntry) -> None:
        async with self._lock:
            self._rows.setdefault(session_id, {})[entry.skill] = (owner, entry)

    async def revoke(self, session_id: str, skill: str) -> None:
        async with self._lock:
            self._rows.get(session_id, {}).pop(skill, None)


class PostgresLedgerStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def load(self, session_id: str) -> Sequence[LedgerEntry]:
        rows = await self._pool.fetch(
            "SELECT skill, patterns, digest, loaded_at FROM session_ledger"
            " WHERE session_id = $1 ORDER BY loaded_at, skill",
            session_id,
        )
        return [
            LedgerEntry(r["skill"], tuple(r["patterns"]), r["digest"], r["loaded_at"]) for r in rows
        ]

    async def record(self, session_id: str, owner: str, entry: LedgerEntry) -> None:
        await self._pool.execute(
            "INSERT INTO session_ledger (session_id, skill, owner, patterns, digest, loaded_at)"
            " VALUES ($1,$2,$3,$4,$5,$6)"
            " ON CONFLICT (session_id, skill) DO UPDATE SET"
            "  patterns = EXCLUDED.patterns, digest = EXCLUDED.digest,"
            "  loaded_at = EXCLUDED.loaded_at",
            session_id, entry.skill, owner, list(entry.patterns), entry.digest, entry.loaded_at,
        )  # fmt: skip

    async def revoke(self, session_id: str, skill: str) -> None:
        await self._pool.execute(
            "DELETE FROM session_ledger WHERE session_id = $1 AND skill = $2", session_id, skill
        )
