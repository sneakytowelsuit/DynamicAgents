"""The repository's own hollow.yaml must build a working host (catches cross-feature clashes
such as an operator MCP server named like the built-in skill-tools server)."""

from __future__ import annotations

from pathlib import Path

import pydantic
import pytest

from hollow.core.config import RESERVED_MCP_SERVER, McpServerConfig
from hollow.gateway import skilltools

ROOT = Path(__file__).resolve().parents[2]


def test_reserved_name_matches_the_gateway() -> None:
    assert RESERVED_MCP_SERVER == skilltools.SERVER_NAME


def test_reserved_mcp_server_name_is_rejected() -> None:
    with pytest.raises(pydantic.ValidationError, match="reserved"):
        McpServerConfig(name=RESERVED_MCP_SERVER, url="http://x/mcp")


async def test_repo_hollow_yaml_builds_a_host() -> None:
    from hollow.host.factory import build_host
    from hollow.store.stores import _open_memory

    host = build_host(ROOT / "hollow.yaml", _open_memory(), with_router=False)
    try:
        assert host.gateway is not None
    finally:
        await host.aclose()


async def test_skill_gates_overlay_with_unknown_gate_fails_at_startup(tmp_path) -> None:
    from hollow.host.factory import build_host
    from hollow.store.stores import _open_memory

    cfg = tmp_path / "hollow.yaml"
    text = (ROOT / "hollow.yaml").read_text()
    cfg.write_text(text + "\nskill_gates:\n  'ticket-*': { requires: [no_such_gate] }\n")
    with pytest.raises(ValueError, match="no_such_gate"):
        build_host(cfg, _open_memory(), with_router=False)


async def test_skill_gates_overlay_known_gate_builds(tmp_path) -> None:
    from hollow.host.factory import build_host
    from hollow.store.stores import _open_memory

    cfg = tmp_path / "hollow.yaml"
    text = (ROOT / "hollow.yaml").read_text()
    cfg.write_text(text + "\nskill_gates:\n  'prod-*': { requires: [manager_or_above] }\n")
    host = build_host(cfg, _open_memory(), with_router=False)
    try:
        assert host.runtime.engine.skill_gates["prod-*"].requires == ["manager_or_above"]
    finally:
        await host.aclose()
