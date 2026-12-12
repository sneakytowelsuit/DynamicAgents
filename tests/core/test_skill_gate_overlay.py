"""Operator `skill_gates` overlay: union semantics, stricter on_deny, validation, and that it
is operator config, not skill content (no fingerprint change)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hollow.core.config import HollowConfig, SkillGateRule
from hollow.core.gates import GateEngine, GateRegistry, overlay_for, stricter
from hollow.core.types import (
    OnDeny,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    ToolCall,
    Verdict,
)
from hollow.sources.fingerprint import fingerprint

CTX = RequestContext("s", "r", Principal("u"), "p")


@pytest.fixture
def eng() -> GateEngine:
    reg = GateRegistry()
    reg.gate("op_gate", message="operator says no")(lambda c: False)
    reg.gate("op_halt", on_deny="halt", message="halted")(lambda c: False)
    reg.gate("skill_gate", message="skill says no")(lambda c: False)
    reg.gate("open_gate")(lambda c: True)
    return GateEngine(reg)


def skill(name="sk", *requires, on_deny=None, tool_requires=None):
    return SkillManifest(
        name, "d", "t", requires=requires, on_deny=on_deny, tool_requires=tool_requires or {}
    )


def rules(**kw) -> dict[str, SkillGateRule]:
    return {k: SkillGateRule(**v) for k, v in kw.items()}


def test_stricter_order():
    assert stricter(OnDeny.ASK, OnDeny.DENY) is OnDeny.DENY
    assert stricter(OnDeny.HALT, OnDeny.DENY) is OnDeny.HALT
    assert stricter(None, OnDeny.ASK) is OnDeny.ASK and stricter(None, None) is None


async def test_overlay_adds_gate_to_a_skill_that_declares_none(eng):
    eng.configure_skill_gates(rules(sk={"requires": ["op_gate"]}))
    d = await eng.evaluate(Stage.LOAD, CTX, skill("sk"))
    assert d.verdict is Verdict.DENY and [o.gate for o in d.outcomes] == ["op_gate"]
    assert (await eng.evaluate(Stage.LOAD, CTX, skill("other"))).allowed


async def test_glob_union_with_skill_gates_and_dedupe(eng):
    eng.configure_skill_gates(
        rules(**{"s*": {"requires": ["op_gate"]}, "sk": {"requires": ["op_gate"]}})
    )
    d = await eng.evaluate(Stage.LOAD, CTX, skill("sk", "skill_gate", "op_gate"))
    assert sorted(o.gate for o in d.outcomes) == ["op_gate", "skill_gate"]


async def test_skill_cannot_weaken_operator_gate_via_on_deny(eng):
    eng.configure_skill_gates(rules(sk={"requires": ["op_halt"]}))
    # the skill asks for approval mode on everything it names; the operator gate stays halt
    d = await eng.evaluate(Stage.LOAD, CTX, skill("sk", "skill_gate", on_deny=OnDeny.ASK))
    modes = {o.gate: o.on_deny for o in d.outcomes}
    assert modes["op_halt"] is OnDeny.HALT and d.halt


async def test_operator_on_deny_is_a_floor_for_all_gates(eng):
    eng.configure_skill_gates(rules(sk={"requires": ["op_gate"], "on_deny": "halt"}))
    d = await eng.evaluate(Stage.LOAD, CTX, skill("sk", "skill_gate", on_deny=OnDeny.ASK))
    assert d.halt and {o.on_deny for o in d.outcomes} == {OnDeny.HALT}


async def test_skill_stricter_wins_over_operator(eng):
    eng.configure_skill_gates(rules(sk={"on_deny": "ask", "requires": ["op_gate"]}))
    d = await eng.evaluate(Stage.LOAD, CTX, skill("sk", "skill_gate", on_deny=OnDeny.HALT))
    assert {o.gate: o.on_deny for o in d.outcomes}["skill_gate"] is OnDeny.HALT


async def test_overlay_tool_requires_union(eng):
    eng.configure_skill_gates(rules(sk={"tool_requires": {"mcp__t__*": ["op_gate"]}}))
    call = ToolCall("mcp__t__x", {}, "d", "t", "x")
    own = skill("sk", tool_requires={"mcp__t__x": ("skill_gate",)})
    assert eng.gates_for_tool(call, own) == ("op_gate", "skill_gate")
    assert eng.gates_for_tool(call, skill("other")) == ()
    d = await eng.evaluate_tool(CTX, own, call)
    assert d.verdict is Verdict.DENY


def test_unknown_gate_name_fails_at_configuration(eng):
    with pytest.raises(ValueError, match="nope"):
        eng.configure_skill_gates(rules(sk={"requires": ["nope"]}))
    with pytest.raises(ValueError, match="nope"):
        eng.configure_skill_gates(rules(sk={"tool_requires": {"t": ["nope"]}}))


def test_config_shape_and_forbid_extra():
    cfg = HollowConfig.model_validate(
        {
            "skill_gates": {
                "ticket-*": {
                    "requires": ["a"],
                    "on_deny": "deny",
                    "tool_requires": {"mcp__x__y": ["b"]},
                }
            }
        }
    )
    ov = overlay_for(cfg.skill_gates, "ticket-desk")
    assert (
        ov.requires == ("a",)
        and ov.on_deny is OnDeny.DENY
        and ov.tool_requires == {"mcp__x__y": ("b",)}
    )
    with pytest.raises(ValidationError):
        HollowConfig.model_validate({"skill_gates": {"x": {"bogus": 1}}})


def test_overlay_does_not_change_the_capability_fingerprint(eng):
    m = skill("sk", "skill_gate")
    before = fingerprint(m, {"SKILL.md": b"x"})
    eng.configure_skill_gates(rules(sk={"requires": ["op_gate"], "on_deny": "halt"}))
    assert fingerprint(m, {"SKILL.md": b"x"}) == before  # sources never see the overlay
