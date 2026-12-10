"""Bridge: the Claude SDK's `session_store` option on top of hollow's TranscriptStore.

One bridge per hollow session. The SDK's SessionKey (project_key, its own session id, optional
subagent subpath) is flattened into the opaque `key` of TranscriptStore, so the hollow session
id stays the storage scope. Only append/load (the required methods) are implemented.
"""

from __future__ import annotations

from typing import Any

from hollow.core.types import TranscriptStore


def flat_key(key: Any) -> str:
    return "/".join([key["project_key"], key["session_id"], key.get("subpath") or ""])


class ClaudeTranscriptBridge:
    def __init__(self, store: TranscriptStore, hollow_session_id: str):
        self.store = store
        self.session_id = hollow_session_id

    async def append(self, key: Any, entries: list[Any]) -> None:
        if entries:
            await self.store.append(self.session_id, flat_key(key), [dict(e) for e in entries])

    async def load(self, key: Any) -> list[Any] | None:
        got = await self.store.load(self.session_id, flat_key(key))
        if got is None:
            return None
        seen: set[str] = set()
        out: list[Any] = []
        for e in got:  # retried batches may repeat entries: uuid is the idempotency key
            u = e.get("uuid")
            if u is not None:
                if u in seen:
                    continue
                seen.add(u)
            out.append(dict(e))
        return out
