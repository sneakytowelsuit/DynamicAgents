"""A scripted `codex app-server` peer for tests: a `Transport` that answers the client's JSON-RPC
requests and runs a per-turn script that plays the model. The script can call hollow's real
gateway with the capability token the adapter put in the child environment, so enforcement is
the real gateway's, not a re-implementation."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from gateway.conftest import mcp_client

from hollow.adapters.codex.config import TOKEN_ENV

Script = Callable[["FakeAppServer", dict[str, Any]], Awaitable[None]]


class FakeAppServer:
    def __init__(
        self,
        script: Script | None = None,
        *,
        gateway: Any = None,
        env: Mapping[str, str] | None = None,
        argv: list[str] | None = None,
        account: Any = {"type": "chatgpt"},  # noqa: B006
        skills: list[dict[str, Any]] | None = None,
        resume_fails: bool = False,
        thread_id: str | None = None,
    ):
        self.script = script
        self.gateway = gateway
        self.env = dict(env or {})
        self.argv = argv or []
        self.account = account
        self.skills = skills or []
        self.resume_fails = resume_fails
        self.thread_id = thread_id or f"thr-{uuid.uuid4().hex[:8]}"
        self.sent: list[dict[str, Any]] = []
        self.client_replies: dict[Any, asyncio.Future[Any]] = {}
        self._out: asyncio.Queue[str | None] = asyncio.Queue()
        self._rid = 1000
        self._item = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.closed = False

    # -- Transport ---------------------------------------------------------------------------

    async def readline(self) -> str | None:
        return await self._out.get()

    async def write(self, line: str) -> None:
        msg = json.loads(line)
        self.sent.append(msg)
        if "method" not in msg:  # the client answering one of our requests
            fut = self.client_replies.get(msg["id"])
            if fut is not None and not fut.done():
                fut.set_result(msg.get("result", msg.get("error")))
            return
        method, params, mid = msg["method"], msg.get("params") or {}, msg.get("id")
        if mid is None:
            return
        try:
            result = self._handle(method, params)
        except _Err as e:
            self.push({"id": mid, "error": {"code": -32000, "message": e.args[0]}})
            return
        self.push({"id": mid, "result": result})
        if method == "turn/start" and self.script is not None:
            self._tasks.append(asyncio.create_task(self._play(params)))

    async def close(self) -> None:
        self.closed = True
        for t in self._tasks:
            t.cancel()
        self._out.put_nowait(None)

    # -- server side -------------------------------------------------------------------------

    def _handle(self, method: str, p: dict[str, Any]) -> Any:
        if method == "initialize":
            return {"userAgent": "hollow/0.167.1 (test)", "codexHome": "/x", "platformOs": "linux"}
        if method == "account/read":
            return {"account": self.account, "requiresOpenaiAuth": True, "workspaceRouting": None}
        if method == "skills/list":
            return {"data": [{"cwd": p["cwds"][0], "skills": self.skills, "errors": []}]}
        if method == "thread/start":
            return {"thread": {"id": self.thread_id}, "approvalPolicy": "on-request"}
        if method == "thread/resume":
            if self.resume_fails:
                raise _Err("no rollout found for thread id")
            self.thread_id = p["threadId"]
            return {"thread": {"id": p["threadId"]}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1", "status": "inProgress", "items": []}}
        if method == "turn/interrupt":
            return {}
        raise _Err(f"unknown method {method}")

    def push(self, obj: Mapping[str, Any]) -> None:
        self._out.put_nowait(json.dumps(obj))

    def notify(self, method: str, **params: Any) -> None:
        self.push({"method": method, "params": {"threadId": self.thread_id, **params}})

    async def ask(self, method: str, **params: Any) -> Any:
        """A server-to-client request; returns the client's result."""
        self._rid += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.client_replies[self._rid] = fut
        self.push(
            {
                "id": self._rid,
                "method": method,
                "params": {"threadId": self.thread_id, "turnId": "turn-1", **params},
            }
        )
        async with asyncio.timeout(5):
            return await fut

    def complete(self, status: str = "completed", **turn: Any) -> None:
        self.notify(
            "turn/completed",
            turn={"id": "turn-1", "status": status, "items": [], "durationMs": 5, **turn},
        )

    def say(self, text: str) -> None:
        self._item += 1
        item = {"type": "agentMessage", "id": f"m{self._item}", "text": text}
        self.notify("item/started", turnId="turn-1", item=item)
        self.notify("item/completed", turnId="turn-1", item=item)

    async def _play(self, params: dict[str, Any]) -> None:
        assert self.script is not None
        try:
            await self.script(self, params)
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # a script bug must fail the test, not hang it
            self.notify("error", turnId="turn-1", willRetry=False, error={"message": repr(e)})
            self.complete("failed", error={"message": repr(e)})

    # -- the model's tool calls, through the real gateway ----------------------------------------

    @property
    def token(self) -> str:
        return self.env[TOKEN_ENV]

    @asynccontextmanager
    async def mcp(self, server: str):
        async with mcp_client(
            self.gateway.asgi, f"/mcp/{server}", {"Authorization": f"Bearer {self.token}"}
        ) as c:
            yield c

    async def tool(self, server: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call a gateway tool like Codex would and report it as an mcpToolCall item."""
        self._item += 1
        iid = f"t{self._item}"
        base = {"type": "mcpToolCall", "id": iid, "server": server, "tool": tool}
        started = {**base, "status": "inProgress", "arguments": args or {}}
        self.notify("item/started", turnId="turn-1", item=started)
        async with self.mcp(server) as c:
            res = await c.call_tool(tool, args or {})
        content = [{"type": "text", "text": getattr(b, "text", "")} for b in res.content]
        done = {
            **base,
            "arguments": args or {},
            "status": "failed" if res.is_error else "completed",
            "result": {"content": content, "structuredContent": None, "_meta": None},
            "error": None,
        }
        self.notify("item/completed", turnId="turn-1", item=done)
        return res

    def methods(self) -> list[str]:
        return [m["method"] for m in self.sent if "method" in m]

    def requests(self, method: str) -> list[dict[str, Any]]:
        return [m.get("params") or {} for m in self.sent if m.get("method") == method]


class _Err(Exception):
    pass
