"""SQLite ticket storage (a file under .state/ or `:memory:` for tests)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    owner TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_via TEXT,
    approvals TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    closed_by TEXT,
    closed_at REAL
)"""


class TicketDB:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute(_SCHEMA)
            self._conn.commit()

    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["approvals"] = json.loads(d["approvals"])
        return d

    def create(
        self,
        *,
        title: str,
        body: str,
        owner: str,
        created_by: str,
        created_via: str | None,
        approvals: list[str],
        created_at: float | None = None,
    ) -> dict[str, Any]:
        tid = f"T-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._conn.execute(
                "INSERT INTO tickets (id,title,body,owner,created_by,created_via,approvals,"
                "created_at) VALUES (?,?,?,?,?,?,?,?)",
                (tid, title, body, owner, created_by, created_via, json.dumps(approvals),
                 created_at if created_at is not None else time.time()),
            )  # fmt: skip
            self._conn.commit()
        return self.get(tid)  # type: ignore[return-value]

    def get(self, tid: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        return self._row(r) if r else None

    def list_for_owner(self, owner: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tickets WHERE owner=? ORDER BY created_at, id", (owner,)
            ).fetchall()
        return [self._row(r) for r in rows]

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tickets ORDER BY created_at, id").fetchall()
        return [self._row(r) for r in rows]

    def close_stale(self, *, older_than_days: float, closed_by: str) -> list[str]:
        now = time.time()
        cutoff = now - older_than_days * 86400
        with self._lock:
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM tickets WHERE status='open' AND created_at <= ? ORDER BY id",
                    (cutoff,),
                )
            ]
            self._conn.executemany(
                "UPDATE tickets SET status='closed', closed_by=?, closed_at=? WHERE id=?",
                [(closed_by, now, i) for i in ids],
            )
            self._conn.commit()
        return ids
