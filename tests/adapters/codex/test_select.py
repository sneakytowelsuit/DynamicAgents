from __future__ import annotations

from pathlib import Path

import pytest

from hollow.adapters.codex import CodexAdapter
from hollow.adapters.select import build_adapter, harness_kind
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry

ROOT = Path(__file__).resolve().parents[3]


def engine():
    return GateEngine(GateRegistry(), InMemoryApprovalStore())


def test_default_is_claude(monkeypatch):
    monkeypatch.delenv("HOLLOW_HARNESS", raising=False)
    assert harness_kind(HollowConfig()) == "claude"


def test_config_and_env_select_codex(monkeypatch):
    monkeypatch.delenv("HOLLOW_HARNESS", raising=False)
    assert harness_kind(HollowConfig(harness={"kind": "codex"})) == "codex"
    monkeypatch.setenv("HOLLOW_HARNESS", "claude")
    assert harness_kind(HollowConfig(harness={"kind": "codex"})) == "claude"
    monkeypatch.setenv("HOLLOW_HARNESS", "gemini")
    with pytest.raises(ValueError, match="unknown harness"):
        harness_kind(HollowConfig())


def test_codex_adapter_from_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOLLOW_HARNESS", "codex")
    monkeypatch.delenv("HOLLOW_CODEX_MODEL", raising=False)
    cfg = HollowConfig(harness={"codex": {"home": str(tmp_path / "ch"), "shell": "read-only"}})
    a = build_adapter(cfg, engine())
    assert isinstance(a, CodexAdapter) and a.profile.name == "codex"
    assert a.settings.model is None and a.settings.shell == "read-only"
    monkeypatch.setenv("HOLLOW_CODEX_MODEL", "m-1")
    assert build_adapter(cfg, engine()).settings.model == "m-1"


async def test_repo_hollow_yaml_builds_a_host_with_the_codex_harness(monkeypatch):
    from hollow.host.factory import build_host
    from hollow.store.stores import _open_memory

    monkeypatch.setenv("HOLLOW_HARNESS", "codex")
    host = build_host(ROOT / "hollow.yaml", _open_memory(), with_router=False)
    try:
        assert host.adapter.name == "codex" and host.profile.name == "codex"
        assert host.gateway is not None
    finally:
        await host.aclose()
