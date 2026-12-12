from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

from hollow.core.gates import default_registry
from hollow.sources import LocalSkillSource

ROOT = Path(__file__).resolve().parents[2]


def _load_gates() -> None:
    sys.path.insert(0, str(ROOT))
    try:
        importlib.import_module("gates.tickets")
    finally:
        sys.path.remove(str(ROOT))


def test_ticket_skills_parse_and_reference_registered_gates() -> None:
    _load_gates()
    skills = {m.name: m for m in asyncio.run(LocalSkillSource(ROOT / "skills").list_skills())}
    desk, admin = skills["ticket-desk"], skills["ticket-admin"]
    assert desk.requires == ("ticket_writer",)
    assert admin.requires == ()  # loads freely; the gate is per tool (hollow.yaml tool_gates)
    assert "mcp__tickets__create_ticket" in desk.allowed_tools
    assert "mcp__tickets__close_stale_tickets" in admin.allowed_tools
    assert "mcp__tickets__close_stale_tickets" not in desk.allowed_tools
    for g in (*desk.requires, "bulk_close_approved"):
        assert default_registry.get(g) is not None
    assert default_registry.get("bulk_close_approved").on_deny.value == "ask"
    assert default_registry.get("bulk_close_approved").scope == "call"


def test_demo_config_gates_only_the_dangerous_tool() -> None:
    from hollow.core.config import load_config
    from hollow.core.gates import GateEngine
    from hollow.core.types import ToolCall

    _load_gates()
    cfg = load_config(ROOT / "hollow.yaml")
    eng = GateEngine(default_registry)
    eng.configure_tools(cfg.tool_gates, [m.to_spec() for m in cfg.mcp_servers])

    def gates(tool: str) -> tuple[str, ...]:
        return eng.gates_for_tool(ToolCall(f"mcp__tickets__{tool}", {}, "", "tickets", tool), None)

    assert gates("close_stale_tickets") == ("ticket_policy", "bulk_close_approved")
    assert gates("whoami") == () and gates("list_tickets") == ()
