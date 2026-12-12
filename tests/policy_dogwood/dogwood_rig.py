"""A small rig for the Dogwood gate tests: real engine, real approval/history stores, an
injectable clock, and `run`, which does what an enforcement point does around the engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hollow.core.config import ApprovalsConfig, HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    Decision,
    Policy,
    Principal,
    RequestContext,
    RoleHierarchy,
    ToolCall,
    Verdict,
)
from hollow.policy.dogwood import bind_history, register_dogwood_gates
from hollow.policy.history import HistoryRecorder, has_dogwood_gate
from hollow.store.stores import Stores

REPO = Path(__file__).resolve().parents[2]
CLOSE = "mcp__tickets__close_stale_tickets"
QUOTA = (REPO / "demo/policies/close_quota.dw").read_text()
NO_EXFIL = (REPO / "demo/policies/no_exfil.dw").read_text()
RELEASE = (REPO / "demo/policies/release_after_tests.dw").read_text()
RUN_TESTS = "mcp__skills__release_notes__run_tests"
PUBLISH = "mcp__skills__release_notes__publish_notes"

HISTORY = {
    "record_fields": {CLOSE: ["older_than_days:long"], PUBLISH: ["version"], RUN_TESTS: ["suite"]},
    "tags": {
        "secret": {"tool": "Read", "field": "file_path", "glob": ["**/.env", "**/secrets/**"]},
        "egress": {"tools": ["WebFetch", "WebSearch", "mcp__web__*"]},
    },
}


def call(name: str, server: str | None = None, tool: str | None = None, **args: Any) -> ToolCall:
    return ToolCall(name, args, args_digest(args), server, tool)


def close(days: int = 30) -> ToolCall:
    return call(CLOSE, "tickets", "close_stale_tickets", older_than_days=days)


def context(
    principal: str = "bob", session: str = "s1", *, roles: set[str] | None = None, **kw: Any
) -> RequestContext:
    return RequestContext(
        session, f"r-{session}", Principal(principal, roles=frozenset(roles or ())), "hi", **kw
    )


@dataclass
class Rig:
    engine: GateEngine
    recorder: HistoryRecorder
    stores: Stores
    registry: GateRegistry
    now: list[float] = field(default_factory=lambda: [1_700_000_000.0])
    log: list[tuple[str, str, str]] = field(default_factory=list)

    def advance(self, seconds: float) -> None:
        self.now[0] += seconds

    async def run(
        self, ctx: RequestContext, c: ToolCall, *, ok: bool = True, execute: bool = True
    ) -> Decision:
        """The enforcement point: gates, consume the grant, record, (pretend to) run."""
        d = await self.engine.evaluate_tool(ctx, None, c)
        if not d.allowed:
            return d
        if d.consume:
            denied = await self.engine.consume(d, ctx, c)
            if denied is not None:
                return denied
        if not has_dogwood_gate(self.registry, d.outcomes):
            await self.recorder.record_request(ctx, c)
        if execute:
            await self.recorder.record_result(ctx, c, ok=ok)
        return d

    async def approvals(self, session: str = "s1") -> list[Any]:
        return list(await self.stores.approvals.list_for_session(session))

    async def grant(self, approval_id: str, by: str = "meg", roles: set[str] | None = None) -> None:
        import types
        from unittest import mock

        from hollow.host import stores as host_stores
        from hollow.host.stores import decide_and_enqueue

        clock = types.SimpleNamespace(time=lambda: self.now[0])
        with mock.patch.object(host_stores, "time", clock):  # the rig's clock, not the wall's
            await self._decide(decide_and_enqueue, approval_id, by, roles)

    async def _decide(self, decide_and_enqueue: Any, approval_id: str, by: str, roles: Any) -> None:
        await decide_and_enqueue(
            self.stores,
            approval_id,
            Principal(by, roles=frozenset(roles or {"manager"})),
            granted=True,
            hierarchy=RoleHierarchy(),
        )

    async def events(self, **kw: Any) -> list[Any]:
        return await self.stores.history.query(**kw)


def verdicts(d: Decision) -> tuple[Verdict, str]:
    return d.verdict, " | ".join(d.reasons)


def build(
    tmp_path: Path,
    stores: Stores,
    gates: dict[str, tuple[str, dict[str, Any]]],
    tool_gates: dict[str, list[str]],
    *,
    history: dict[str, Any] | None = None,
) -> Rig:
    """`gates`: name -> (policy source, gate config). One .dw file per gate under tmp_path."""
    gate_cfg = {}
    for name, (source, cfg) in gates.items():
        path = tmp_path / f"{name}.dw"
        path.write_text(source)
        gate_cfg[name] = {"policy": str(path), **cfg}
    config = HollowConfig.model_validate(
        {
            "history": history if history is not None else HISTORY,
            "dogwood_gates": gate_cfg,
            "tool_gates": tool_gates,
        }
    )
    reg = GateRegistry()
    register_dogwood_gates(reg, config)
    rig_now = [1_700_000_000.0]
    rec = HistoryRecorder(stores.history, config.history, harness="test", clock=lambda: rig_now[0])
    bind_history(reg, rec)
    eng = GateEngine(
        reg,
        stores.approvals,
        approvals_config=ApprovalsConfig(summary_review="optional"),
        tool_gates=tool_gates,
    )
    return Rig(eng, rec, stores, reg, rig_now)


__all__ = ["Policy", "Rig", "build", "call", "close", "context", "verdicts"]
