import json

from hollow.core.gates import GateEngine, GateRegistry

from .test_hooks import decided, events, make, manifest, pre


def problem_of(reason: str) -> dict:
    head, sep, tail = reason.partition("\nproblem+json: ")
    assert sep and head
    return json.loads(tail.splitlines()[0])


async def real_engine_hook(tmp_path, gate_fn, on_deny="deny", skills=None):
    reg = GateRegistry()
    reg.gate("g", on_deny=on_deny, message="gate said no")(gate_fn)
    eng = GateEngine(reg)
    sk = manifest("w")
    sk = type(sk)(**{**sk.__dict__, "requires": ("g",)})
    st, h, _ = make(tmp_path, [sk], eng)
    return st, h


async def test_skill_denial_contains_problem(tmp_path):
    st, h = await real_engine_hook(tmp_path, lambda g: False)
    d, reason = decided(await h.pre_tool_use(pre("Skill", skill="w")))
    assert d == "deny" and reason.startswith("BLOCKED (cannot be approved): gate said no.")
    assert "can't be approved" in reason and "Skill 'w' was denied" in reason
    p = problem_of(reason)
    assert p["type"].endswith("gate-denied") and p["gate"] == "g" and p["skill"] == "w"
    gate_ev = events(st)[0]
    assert gate_ev.data["problem"]["type"] == p["type"]
    assert gate_ev.data["outcomes"][0]["problem"]["gate"] == "g"


async def test_halt_event_has_problems_and_text(tmp_path):
    st, h = await real_engine_hook(tmp_path, lambda g: False, on_deny="halt")
    d, reason = decided(await h.pre_tool_use(pre("Skill", skill="w")))
    assert d == "deny" and problem_of(reason)["type"].endswith("gate-halted")
    assert reason.startswith("BLOCKED (cannot be approved): gate said no.")
    assert problem_of(reason)["approvable"] is False and problem_of(reason)["next_steps"]
    halted = [e for e in events(st) if e.type == "halted"][0]
    assert halted.data["reasons"] and halted.data["problems"][0]["category"] == "halted"


async def test_unknown_skill_and_bypass_and_tool_denials(tmp_path):
    st, h, _ = make(tmp_path, [manifest("w", ["Bash(echo:*)"])])
    _, reason = decided(await h.pre_tool_use(pre("Skill", skill="nope")))
    assert problem_of(reason)["type"].endswith("skill-unavailable")
    _, reason = decided(
        await h.pre_tool_use(pre("Read", file_path=str(st.skills_dir / "w/SKILL.md")))
    )
    assert problem_of(reason)["type"].endswith("skill-not-loaded")
    _, reason = decided(await h.pre_tool_use(pre("Bash", command="echo hi")))
    p = problem_of(reason)
    assert p["type"].endswith("tool-not-permitted") and p["tool"] == "Bash"
    assert p["unlocked_by"] == ["w"] and p["status"] == 403
    _, reason = decided(await h.pre_tool_use(pre("Read", file_path="/etc/passwd")))
    assert problem_of(reason)["type"].endswith("tool-not-permitted")


async def test_approval_required_text_and_event(tmp_path):
    from hollow.core.approvals import InMemoryApprovalStore

    reg = GateRegistry()
    reg.gate("g", on_deny="ask", message="needs ok")(lambda g: False)
    eng = GateEngine(reg, InMemoryApprovalStore())
    sk = type(manifest("w"))(**{**manifest("w").__dict__, "requires": ("g",)})
    st, h, _ = make(tmp_path, [sk], eng)
    _, reason = decided(await h.pre_tool_use(pre("Skill", skill="w")))
    p = problem_of(reason)
    assert p["type"].endswith("approval-required") and p["approval_id"] in reason.split("\n")[0]
    assert reason.startswith(
        f"WAITING FOR APPROVAL (approval id {p['approval_id']}): awaiting approval: needs ok."
    )
    assert p["approvable"] is True and "Waiting for approval from" in p["next_steps"][0]
    ev = [e for e in events(st) if e.type == "approval_requested"][0]
    assert ev.data["problem"]["approval_id"] == p["approval_id"]
