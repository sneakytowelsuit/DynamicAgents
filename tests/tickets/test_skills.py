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
    assert admin.requires == ("bulk_close_approved",)
    assert "mcp__tickets__create_ticket" in desk.allowed_tools
    assert "mcp__tickets__close_stale_tickets" in admin.allowed_tools
    assert "mcp__tickets__close_stale_tickets" not in desk.allowed_tools
    for g in (*desk.requires, *admin.requires):
        assert default_registry.get(g) is not None
    assert default_registry.get("bulk_close_approved").on_deny.value == "ask"
