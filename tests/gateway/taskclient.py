"""A minimal MCP client for the tasks extension (SEP-2663), for the gateway tests: advertises the
capability, receives the claimed `task` result shape, and drives `tasks/*` by hand."""

from __future__ import annotations

from typing import Any, Literal

import mcp_types as types
from mcp.client.client import Client
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from pydantic import ConfigDict, Field, TypeAdapter

from hollow.gateway.denials import TASKS_EXT

RAW = TypeAdapter(dict[str, Any])


class TaskCreated(types.Result):
    model_config = ConfigDict(extra="allow")
    result_type: Literal["task"] = Field(default="task", alias="resultType")
    task_id: str = Field(alias="taskId")
    status: str = "working"


async def _no_resolve(
    r: TaskCreated, ctx: ClaimContext
) -> types.CallToolResult:  # pragma: no cover
    raise AssertionError("tests drive tasks by hand (allow_claimed=True)")


class TasksClient(ClientExtension):
    identifier = TASKS_EXT

    def claims(self):  # type: ignore[no-untyped-def]
        return [ResultClaim(result_type="task", model=TaskCreated, resolve=_no_resolve)]


class _P(types.RequestParams):
    task_id: str


def _req(method: str, task_id: str) -> Any:
    class R(types.Request[_P, Literal["tasks/get", "tasks/cancel", "tasks/update"]]):
        pass

    return R(method=method, params=_P(task_id=task_id))  # type: ignore[arg-type]


async def call(c: Client, name: str, args: dict[str, Any]) -> Any:
    """tools/call that may come back as a task: CallToolResult or TaskCreated."""
    return await c.session.call_tool(name, args, allow_claimed=True)


async def tasks_get(c: Client, task_id: str) -> dict[str, Any]:
    return await c.session.send_request(_req("tasks/get", task_id), RAW)  # type: ignore[no-any-return]


async def tasks_cancel(c: Client, task_id: str) -> dict[str, Any]:
    return await c.session.send_request(_req("tasks/cancel", task_id), RAW)  # type: ignore[no-any-return]
