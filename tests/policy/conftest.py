"""Shared rig for the AuthZEN gate tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import ApprovalsConfig, HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    ApproverPolicy,
    Policy,
    Principal,
    RequestContext,
    SkillManifest,
    ToolCall,
    server_trusted,
)
from hollow.policy.gate import register_authzen_gates

SERVER = "tickets"
TOOL = "close_stale_tickets"

MAPPING = {
    "evaluation": {
        "action": {"name": TOOL},
        "resource": {"type": "ticket_queue", "id": "all-open"},
        "context": {"older_than_days": "$params.arguments.older_than_days"},
    }
}


def config(**gate: Any) -> HollowConfig:
    return HollowConfig.model_validate(
        {
            "policy": {
                "pdps": {
                    "p": {"url": "http://localhost:8302", "timeout_s": 1, "approval_key_env": "K"}
                }
            },
            "authzen_gates": {
                "pol": {"pdp": "p", "on_deny": "ask", "approvers": {"min_level": "manager"}, **gate}
            },
            "mcp_servers": [
                {
                    "name": SERVER,
                    "url": "http://t/mcp",
                    "tool_gates": {TOOL: ["pol"]},
                    "authzen_mappings": {TOOL: {"x-authzen-mapping": MAPPING}},
                }
            ],
        }
    )


class FakePdp:
    """A scripted PDP behind httpx.MockTransport. `handler(body) -> dict | httpx.Response`."""

    def __init__(self, handler: Callable[[dict[str, Any]], Any]):
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
        self.transport = httpx.MockTransport(self._serve)

    def _serve(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        out = self.handler(body)
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json=out)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("K", "test-approval-key-0123456789abcdef")


def make(pdp_transport, cfg: HollowConfig | None = None):
    cfg = cfg or config()
    reg = GateRegistry()
    register_authzen_gates(reg, cfg, transport=pdp_transport)
    store = InMemoryApprovalStore()
    eng = GateEngine(
        reg,
        store,
        default_approvers=ApproverPolicy(min_level="admin"),
        approvals_config=ApprovalsConfig(summary_review="optional"),
        approval_ttl_s=1000,
        servers=[m.to_spec() for m in cfg.mcp_servers],
    )
    return eng, store


def ctx(principal: Principal | None = None, hints: dict | None = None, session="s1"):
    who = principal or Principal("bob", roles=frozenset({"user", "senior"}))
    return RequestContext(
        session,
        "r1",
        who,
        "close old tickets",
        policy=Policy(client_hints=hints or {}),
        trusted=server_trusted(who, {"office": "berlin"}),
    )


def call(days: Any = 7, **extra: Any) -> ToolCall:
    args = {"older_than_days": days, **extra}
    return ToolCall(f"mcp__{SERVER}__{TOOL}", args, args_digest(args), SERVER, TOOL)


SK = SkillManifest("ticket-admin", "d", "local", digest="abc")
