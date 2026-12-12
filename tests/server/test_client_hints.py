"""Client-supplied policy hints must never satisfy a gate (security review finding 1)."""

from __future__ import annotations

import asyncio
import importlib
import inspect
from pathlib import Path

import pytest

from hollow.core.gates import GateEngine, default_registry
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    GateContext,
    Policy,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    ToolCall,
    Verdict,
    server_trusted,
)

from .conftest import Server, wait_for
from .test_api import new_session, types

TOOL = "mcp__tickets__close_stale_tickets"
EXPLOIT = {
    "bulk_close_approved": True,
    "release_approved": True,
    "approved": True,
    "offline": False,
}


@pytest.fixture(autouse=True)
def _demo_gates(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLLOW_BULK_CLOSE_OK", raising=False)
    monkeypatch.delenv("HOLLOW_RELEASE_OK", raising=False)
    root = str(Path(__file__).resolve().parents[2])
    monkeypatch.syspath_prepend(root)
    for mod in ("gates.example", "gates.tickets"):
        importlib.import_module(mod)


def tool_decision(req: RequestContext):
    from hollow.store import open_stores

    async def go():
        stores = await open_stores(None)
        eng = GateEngine(
            default_registry, stores.approvals, tool_gates={TOOL: ("bulk_close_approved",)}
        )
        args = {"older_than_days": 30}
        skill = SkillManifest("ticket-admin", "d", "t", digest="d1")
        req.approvals = stores.approvals
        return await eng.evaluate_tool(req, skill, ToolCall(TOOL, args, args_digest(args)))

    return asyncio.run(go())


@pytest.mark.parametrize("key", ["attributes", "client_hints"])
def test_exploit_request_does_not_skip_approval(server: Server, key: str):
    c = server.client("alice", "user")
    sid = new_session(c)
    r = c.post(f"/api/sessions/{sid}/messages", json={"prompt": "hi", "policy": {key: EXPLOIT}})
    assert r.status_code == 202
    wait_for(lambda: "done" in types(c, sid))
    req = server.adapter.requests[-1]
    assert req.policy.client_hints["bulk_close_approved"] is True  # carried, but as a hint
    assert "bulk_close_approved" not in req.trusted
    d = tool_decision(req)
    assert d.verdict is Verdict.PENDING  # approval still required


def test_trusted_context_still_grants():
    req = RequestContext("s1", "r1", Principal("alice"), "p", trusted={"bulk_close_approved": True})
    assert tool_decision(req).verdict is Verdict.ALLOW


def test_allow_deny_skills_only_narrow():
    from hollow.core.gates import check_policy

    assert check_policy(Policy(), "anything").verdict is Verdict.ALLOW
    assert check_policy(Policy(deny_skills=("x",)), "x").verdict is Verdict.DENY
    assert check_policy(Policy(allow_skills=("y",)), "x").verdict is Verdict.DENY


def test_server_trusted_ignores_client_input():
    t = server_trusted(Principal("a", roles=frozenset({"r"})), {"op": 1})
    assert t == {"op": 1, "subject": "a", "roles": ["r"]}


def test_no_demo_gate_allows_on_client_hints(monkeypatch: pytest.MonkeyPatch):
    """Every registered demo gate, given maximal client hints and empty trusted context, must
    not return ALLOW because of them (network_available is exempt: it only reads a hint to deny
    and its allow depends on connectivity, not on the hint)."""
    monkeypatch.setattr(
        "socket.create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    hints = {name: True for name in [*EXPLOIT, *default_registry.names()]}
    req = RequestContext("s", "r", Principal("alice"), "p", policy=Policy(client_hints=hints))
    ctx = GateContext(Stage.TOOL, req, None)
    for name in default_registry.names():
        spec = default_registry.get(name)
        if getattr(spec.predicate, "__module__", "") not in {"gates.example", "gates.tickets"}:
            continue  # only the demo gates (rbac helper gates read the principal, not hints)
        res = spec.predicate(ctx)
        if inspect.isawaitable(res):
            res = asyncio.run(res)
        allowed = res is True or (hasattr(res, "verdict") and res.verdict is Verdict.ALLOW)
        assert not allowed, f"gate {name} granted on client input"


def test_demo_gate_sources_do_not_read_hints_to_grant():
    root = Path(__file__).resolve().parents[2] / "gates"
    for f in root.glob("*.py"):
        src = f.read_text()
        for i, line in enumerate(src.splitlines(), 1):
            if "client_hints" in line:
                assert f.name == "example.py" and "offline" in line, (
                    f"{f.name}:{i} reads client_hints"
                )
