"""The gateway writes the event history (docs/policy-dogwood.md): request, response, error."""

from __future__ import annotations

from pathlib import Path

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import ApprovalsConfig, HistoryConfig, HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.policy.dogwood import bind_history, register_dogwood_gates
from hollow.policy.history import HistoryRecorder
from hollow.store.history import MemoryHistoryStore
from hollow.store.ledger import MemoryLedgerStore

from .conftest import skill
from .test_gateway import text_of
from .test_stateless import FakeSource

REPO = Path(__file__).resolve().parents[2]
ECHO = skill("echoer", "mcp__fake__echo", "mcp__fake__whoami", "mcp__fake__boom")
HISTORY = {
    "record_fields": {"mcp__fake__echo": ["text"]},
    "tags": {"egress": {"tools": ["mcp__fake__echo"]}},
}


def recorder(store):
    return HistoryRecorder(store, HistoryConfig.model_validate(HISTORY), harness="claude_sdk")


async def call(rig, tool, **args):
    async with rig.client() as c:
        return await c.call_tool(tool, args)


def shape(events):
    return [(e.action, e.kind, e.status) for e in events]


async def test_an_ungated_call_leaves_a_request_and_a_response(make_rig):
    store = MemoryHistoryStore()
    rig = make_rig(
        visible=[ECHO], loaded=[ECHO], engine=GateEngine(GateRegistry()),
        gateway_kw={"history": recorder(store)},
    )  # fmt: skip
    res = await call(rig, "echo", text="hello")
    assert not res.is_error
    events = await store.query()
    assert shape(events) == [
        ("mcp__fake__echo", "request", "allowed"), ("mcp__fake__echo", "response", "ok"),
    ]  # fmt: skip
    first = events[0]
    assert first.principal == "bob" and first.session_id == "s1" and first.harness == "claude_sdk"
    assert first.server == "fake" and first.tool == "echo" and first.gate is None
    assert first.fields == {"text": "hello"} and first.tags == ("egress",)
    assert len(first.call_key) == 64


async def test_a_failing_call_leaves_an_error(make_rig):
    store = MemoryHistoryStore()
    rig = make_rig(
        visible=[ECHO], loaded=[ECHO], engine=GateEngine(GateRegistry()),
        gateway_kw={"history": recorder(store)},
    )  # fmt: skip
    res = await call(rig, "boom")
    assert res.is_error
    assert shape(await store.query()) == [
        ("mcp__fake__boom", "request", "allowed"), ("mcp__fake__boom", "error", "error"),
    ]  # fmt: skip


async def test_a_refused_call_leaves_nothing(make_rig):
    store = MemoryHistoryStore()
    reg = GateRegistry()
    reg.gate("never", message="no")(lambda c: False)
    rig = make_rig(
        visible=[ECHO], loaded=[ECHO], engine=GateEngine(reg),
        tool_gates={"echo": ("never",)}, gateway_kw={"history": recorder(store)},
    )  # fmt: skip
    assert (await call(rig, "echo", text="x")).is_error
    assert await store.query() == []


async def test_a_dogwood_gated_call_has_exactly_one_request_row(make_rig, tmp_path):
    policy = tmp_path / "p.dw"
    policy.write_text(
        "permit (principal, action, resource);\n"
        'forbid (principal, action == Hollow::Action::"mcp__fake__echo", resource)\n'
        'when { context.input has text && context.input.text == "blocked" };\n'
    )
    cfg = HollowConfig.model_validate(
        {"history": HISTORY, "dogwood_gates": {"dw": {"policy": str(policy)}}}
    )
    reg = GateRegistry()
    register_dogwood_gates(reg, cfg)
    store = MemoryHistoryStore()
    rec = recorder(store)
    bind_history(reg, rec)
    eng = GateEngine(
        reg, InMemoryApprovalStore(), approvals_config=ApprovalsConfig(summary_review="optional")
    )
    rig = make_rig(
        visible=[ECHO], loaded=[ECHO], engine=eng, tool_gates={"echo": ("dw",)},
        gateway_kw={"history": rec},
    )  # fmt: skip
    assert not (await call(rig, "echo", text="fine")).is_error
    res = await call(rig, "echo", text="blocked")
    assert res.is_error and "dw" in text_of(res)
    events = await store.query()
    assert [(e.kind, e.status, e.gate) for e in events] == [
        ("request", "allowed", "dw"), ("response", "ok", None), ("request", "denied", "dw"),
    ]  # fmt: skip
    assert len(rig.downstream.seen) == 1  # the blocked call never reached downstream


async def test_a_skill_load_through_the_gateway_is_recorded(make_rig):
    store = MemoryHistoryStore()
    rig = make_rig(
        visible=[ECHO], loaded=[], engine=GateEngine(GateRegistry()),
        gateway_kw={
            "history": recorder(store), "sources": FakeSource(ECHO), "ledgers": MemoryLedgerStore(),
        },
    )  # fmt: skip
    async with rig.client("/mcp/skills") as c:
        res = await c.call_tool("load_skill", {"skill": "echoer"})
    assert not res.is_error
    (e,) = await store.query()
    assert (e.action, e.kind, e.status, e.fields) == (
        "skill_load", "response", "ok", {"skill": "echoer"}
    )  # fmt: skip


async def test_release_gate_end_to_end_with_the_real_demo_skill(make_rig, tmp_path):
    """The repo's release-notes skill: publish is refused until run_tests passed, and a failing
    run (the script exits 1) is an error event that does not unlock it."""
    import shutil

    repo = REPO
    cfg = HollowConfig.model_validate(
        {
            "history": {"record_fields": {"mcp__skills__release_notes__run_tests": ["suite"]}},
            "dogwood_gates": {
                "release_after_tests": {
                    "policy": str(repo / "demo/policies/release_after_tests.dw"),
                    "scope": "session",
                }
            },
            "tool_gates": {"mcp__skills__release_notes__publish_notes": ["release_after_tests"]},
        }
    )
    reg = GateRegistry()
    register_dogwood_gates(reg, cfg)
    store = MemoryHistoryStore()
    rec = HistoryRecorder(store, cfg.history, harness="claude_sdk")
    bind_history(reg, rec)
    eng = GateEngine(reg, tool_gates=cfg.tool_gates)
    rn = skill(
        "release-notes",
        "mcp__skills__release_notes__run_tests",
        "mcp__skills__release_notes__publish_notes",
    )
    rig = make_rig(visible=[rn], loaded=[rn], engine=eng, gateway_kw={"history": rec})
    shutil.copytree(repo / "skills/release-notes", rig.sessions.handle.skills_dir / "release-notes")
    pub = {"version": "1.0.0", "notes": "## 1.0.0\n- x"}

    async def go(tool, **args):
        async with rig.client("/mcp/skills") as c:
            return await c.call_tool(tool, args)

    res = await go("release_notes__publish_notes", **pub)
    assert res.is_error and "Run the tests first" in text_of(res)
    assert (await go("release_notes__run_tests", suite="unit", failures=2)).is_error
    assert (
        await go("release_notes__publish_notes", **pub)
    ).is_error  # a failing run unlocks nothing
    assert not (await go("release_notes__run_tests", suite="unit")).is_error
    res = await go("release_notes__publish_notes", **pub)
    assert not res.is_error and "Published release notes for 1.0.0" in text_of(res)
    tests_run = [
        (e.kind, e.fields) for e in await store.query() if e.action.endswith("__run_tests")
    ]
    assert tests_run == [
        ("request", {"suite": "unit"}), ("error", {"suite": "unit"}),
        ("request", {"suite": "unit"}), ("response", {"suite": "unit"}),
    ]  # fmt: skip
