"""Value types shared by the gateway's direct-call path and its task path."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import mcp_types as types

from hollow.core.toolgate import args_digest
from hollow.core.types import ToolCall
from hollow.gateway.session import SessionHandle
from hollow.gateway.tokens import Capability


@dataclass
class Outcome:
    """What running a gated call produced, for both the direct and the task path."""

    result: types.CallToolResult
    #: did the tool run? "no" (nothing happened), "yes", or "unknown" (started, outcome unknown)
    ran: Literal["no", "yes", "unknown"] = "no"
    claimed: bool = False  # the execution claim was taken (tasks)
    lost_claim: bool = False  # somebody else holds the claim: do nothing
    denied: bool = False  # refused after the claim (the approval could not be used)
    waiting: bool = False  # a credential needs the user to be present: try again later


@dataclass
class Call:
    handle: SessionHandle
    cap: Capability
    server: str
    tool: str
    full: str
    args: dict[str, Any]
    skill: str | None
    ids: tuple[str, ...]
    approvers: tuple[str, ...]
    t0: float
    tasks: bool = False  # the client declared the tasks extension on this request

    @property
    def tool_call(self) -> ToolCall:
        return ToolCall(self.full, self.args, args_digest(self.args), self.server, self.tool)
