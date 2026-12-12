"""core.loading.load_skill: the one function behind the Claude Skill hook and gateway load_skill."""

from __future__ import annotations

from hollow.adapters.claude_sdk.adapter import default_ledger
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.loading import load_skill
from hollow.core.types import OnDeny, Principal, RequestContext, SkillManifest, Verdict
from hollow.store import open_stores


def make(gate_ok: bool, on_deny: OnDeny = OnDeny.DENY):
    reg = GateRegistry()
    reg.gate("g", on_deny=on_deny, message="nope")(lambda ctx: gate_ok)
    return reg


def skill(*requires: str) -> SkillManifest:
    return SkillManifest(
        "deploy", "d", "t", allowed_tools=("Bash(git:*)", "mcp__t__x"), requires=requires,
        digest="dg",
    )  # fmt: skip


async def test_allowed_unlocks_ledger_and_records_in_store():
    async with open_stores(None) as stores:
        eng = GateEngine(make(True), stores.approvals)
        ctx = RequestContext("s1", "r1", Principal("alice"), "hi", approvals=stores.approvals)
        ledger = default_ledger(["Read"])
        res = await load_skill(eng, ctx, skill("g"), ledger, stores.ledgers)
        assert res.allowed and res.text is None
        assert [e[0] for e in res.events] == ["gate", "skill_loaded"]
        assert ledger.permits("mcp__t__x", {}) and ledger.permits("Bash", {"command": "git log"})
        (e,) = await stores.ledgers.load("s1")
        assert e.skill == "deploy" and e.patterns == ("Bash(git:*)", "mcp__t__x")
        assert e.digest == "dg"


async def test_denied_leaves_ledger_alone_and_gives_model_text():
    async with open_stores(None) as stores:
        eng = GateEngine(make(False), stores.approvals)
        ctx = RequestContext("s1", "r1", Principal("alice"), "hi", approvals=stores.approvals)
        ledger = default_ledger(["Read"])
        res = await load_skill(eng, ctx, skill("g"), ledger, stores.ledgers)
        assert not res.allowed and not res.halt
        assert "was denied by a gate" in (res.text or "")
        assert not ledger.permits("mcp__t__x", {})
        assert await stores.ledgers.load("s1") == []


async def test_pending_and_halt_texts():
    async with open_stores(None) as stores:
        ctx = RequestContext("s1", "r1", Principal("alice"), "hi", approvals=stores.approvals)
        eng = GateEngine(make(False, OnDeny.ASK), stores.approvals)
        res = await load_skill(eng, ctx, skill("g"), default_ledger([]), stores.ledgers)
        assert res.pending and res.decision.verdict is Verdict.PENDING
        assert "will load once it is approved" in (res.text or "")
        assert [e[0] for e in res.events] == ["gate", "approval_requested"]
        eng = GateEngine(make(False, OnDeny.HALT), stores.approvals)
        res = await load_skill(eng, ctx, skill("g"), default_ledger([]), stores.ledgers)
        assert res.halt and "The request is halted" in (res.text or "")
        assert [e[0] for e in res.events] == ["gate", "halted"]


async def test_already_loaded_skips_gates():
    async with open_stores(None) as stores:
        eng = GateEngine(make(False), stores.approvals)  # would deny
        ctx = RequestContext("s1", "r1", Principal("alice"), "hi", approvals=stores.approvals)
        ledger = default_ledger([])
        res = await load_skill(eng, ctx, skill("g"), ledger, stores.ledgers, loaded=True)
        assert res.allowed and res.events == [] and ledger.permits("mcp__t__x", {})
