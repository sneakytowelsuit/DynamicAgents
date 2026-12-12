"""TaskStore (hollow.core.types): durable MCP tasks (SEP-2663 / SEP-2848). Memory and Postgres
behave identically (tests/store/test_ledger_tasks.py). Every transition is compare-and-set."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import asyncpg

from hollow.core.types import TERMINAL_TASK_STATUSES, McpTask, TaskStatus


class MemoryTaskStore:
    def __init__(self) -> None:
        self._tasks: dict[str, McpTask] = {}
        self._lock = asyncio.Lock()

    async def create(self, task: McpTask) -> McpTask:
        async with self._lock:
            if task.task_id in self._tasks:
                raise ValueError(f"task {task.task_id} exists")
            self._tasks[task.task_id] = task
            return task

    async def get(self, task_id: str) -> McpTask | None:
        return self._tasks.get(task_id)

    async def for_approval(self, approval_id: str) -> Sequence[McpTask]:
        return [t for t in self._tasks.values() if not t.terminal and approval_id in t.approval_ids]

    async def list_open(self, limit: int = 100) -> Sequence[McpTask]:
        open_ = [t for t in self._tasks.values() if not t.terminal]
        return sorted(open_, key=lambda t: t.created_at)[:limit]

    async def claim(self, task_id: str, token: str, *, at: float) -> McpTask | None:
        async with self._lock:
            t = self._tasks.get(task_id)
            if t is None or not t.pending:
                return None
            t = replace(t, claim_token=token, claimed_at=at, updated_at=at, status_message=None)
            self._tasks[task_id] = t
            return t

    async def finish(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        at: float,
        claim_token: str | None = None,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
        disposition: str | None = None,
        message: str | None = None,
    ) -> McpTask | None:
        async with self._lock:
            t = self._tasks.get(task_id)
            if t is None or t.terminal or t.claim_token != claim_token:
                return None
            t = replace(
                t,
                status=status,
                updated_at=at,
                result=dict(result) if result is not None else None,
                error=dict(error) if error is not None else None,
                disposition=disposition,
                status_message=message,
            )
            self._tasks[task_id] = t
            return t

    async def set_message(self, task_id: str, message: str | None, *, at: float) -> None:
        async with self._lock:
            t = self._tasks.get(task_id)
            if t is not None and not t.terminal:
                self._tasks[task_id] = replace(t, status_message=message, updated_at=at)


def _task(r: asyncpg.Record) -> McpTask:
    return McpTask(
        task_id=r["task_id"],
        session_id=r["session_id"],
        owner=r["owner"],
        kind=r["kind"],
        name=r["name"],
        server=r["server"],
        tool=r["tool"],
        args=r["args"],
        approval_ids=tuple(r["approval_ids"]),
        request_id=r["request_id"],
        status=r["status"],
        status_message=r["status_message"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        ttl_ms=r["ttl_ms"],
        poll_interval_ms=r["poll_interval_ms"],
        claim_token=r["claim_token"],
        claimed_at=r["claimed_at"],
        result=r["result"],
        error=r["error"],
        disposition=r["disposition"],
    )


_TERMINAL = tuple(TERMINAL_TASK_STATUSES)


class PostgresTaskStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create(self, t: McpTask) -> McpTask:
        r = await self._pool.fetchrow(
            "INSERT INTO mcp_tasks (task_id, session_id, owner, kind, name, server, tool, args,"
            " approval_ids, request_id, status, status_message, created_at, updated_at, ttl_ms,"
            " poll_interval_ms) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)"
            " RETURNING *",
            t.task_id, t.session_id, t.owner, t.kind, t.name, t.server, t.tool, dict(t.args),
            list(t.approval_ids), t.request_id, t.status, t.status_message, t.created_at,
            t.updated_at, t.ttl_ms, t.poll_interval_ms,
        )  # fmt: skip
        return _task(r)

    async def get(self, task_id: str) -> McpTask | None:
        r = await self._pool.fetchrow("SELECT * FROM mcp_tasks WHERE task_id = $1", task_id)
        return _task(r) if r else None

    async def for_approval(self, approval_id: str) -> Sequence[McpTask]:
        rows = await self._pool.fetch(
            "SELECT * FROM mcp_tasks WHERE status <> ALL($1::text[]) AND approval_ids ? $2",
            list(_TERMINAL), approval_id,
        )  # fmt: skip
        return [_task(r) for r in rows]

    async def list_open(self, limit: int = 100) -> Sequence[McpTask]:
        rows = await self._pool.fetch(
            "SELECT * FROM mcp_tasks WHERE status <> ALL($1::text[]) ORDER BY created_at LIMIT $2",
            list(_TERMINAL), limit,
        )  # fmt: skip
        return [_task(r) for r in rows]

    async def claim(self, task_id: str, token: str, *, at: float) -> McpTask | None:
        r = await self._pool.fetchrow(
            "UPDATE mcp_tasks SET claim_token = $2, claimed_at = $3, updated_at = $3,"
            " status_message = NULL WHERE task_id = $1 AND claim_token IS NULL"
            " AND status <> ALL($4::text[]) RETURNING *",
            task_id, token, at, list(_TERMINAL),
        )  # fmt: skip
        return _task(r) if r else None

    async def finish(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        at: float,
        claim_token: str | None = None,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
        disposition: str | None = None,
        message: str | None = None,
    ) -> McpTask | None:
        r = await self._pool.fetchrow(
            "UPDATE mcp_tasks SET status = $2, updated_at = $3, result = $4, error = $5,"
            " disposition = $6, status_message = $7 WHERE task_id = $1"
            " AND status <> ALL($8::text[]) AND claim_token IS NOT DISTINCT FROM $9 RETURNING *",
            task_id, status, at,
            dict(result) if result is not None else None,
            dict(error) if error is not None else None,
            disposition, message, list(_TERMINAL), claim_token,
        )  # fmt: skip
        return _task(r) if r else None

    async def set_message(self, task_id: str, message: str | None, *, at: float) -> None:
        await self._pool.execute(
            "UPDATE mcp_tasks SET status_message = $2, updated_at = $3 WHERE task_id = $1"
            " AND status <> ALL($4::text[])",
            task_id, message, at, list(_TERMINAL),
        )  # fmt: skip
