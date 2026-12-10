import asyncio

import pytest

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import (
    GateResult,
    OnDeny,
    Policy,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    Verdict,
)


def ctx(session="s1", policy=None):
    return RequestContext(
        session_id=session, request_id="r", principal=Principal("u"), prompt="p",
        policy=policy or Policy(),
    )


def skill(*requires, on_deny=None, name="sk"):
    return SkillManifest(name=name, description="d", source="t", requires=requires, on_deny=on_deny)


@pytest.fixture
def reg():
    r = GateRegistry()

    @r.gate("ok")
    def _ok(g):
        return True

    @r.gate("no", message="Nope")
    async def _no(g):
        return False

    @r.gate("no_plain")
    def _np(g):
        return False

    @r.gate("boom")
    def _boom(g):
        raise RuntimeError("kaput")

    @r.gate("slow")
    async def _slow(g):
        await asyncio.sleep(5)
        return True

    @r.gate("halty", on_deny="halt", message="stop")
    def _h(g):
        return False

    @r.gate("asky", on_deny=OnDeny.ASK, message="need approval")
    def _a(g):
        return False

    @r.gate("res")
    def _res(g):
        return GateResult.deny("custom")

    return r


async def test_allow_and_messages(reg):
    e = GateEngine(reg)
    assert (await e.evaluate(Stage.LOAD, ctx(), skill("ok"))).allowed
    assert (await e.evaluate(Stage.LOAD, ctx(), skill())).allowed
    d = await e.evaluate(Stage.LOAD, ctx(), skill("no", "no_plain", "res"))
    assert d.verdict is Verdict.DENY and not d.halt
    assert d.reasons == ["Nope", "gate 'no_plain' denied", "custom"]


async def test_exception_timeout_unknown_fail_closed(reg):
    e = GateEngine(reg, timeout_s=0.05)
    d = await e.evaluate(Stage.LOAD, ctx(), skill("boom", "slow", "missing", "ok"))
    assert d.verdict is Verdict.DENY
    text = " | ".join(d.reasons)
    assert "kaput" in text and "timed out" in text and "not registered" in text
    assert len(d.outcomes) == 4


async def test_unknown_gate_with_ask_override_does_not_ask(reg):
    e = GateEngine(reg, InMemoryApprovalStore())
    d = await e.evaluate(Stage.LOAD, ctx(), skill("missing", on_deny=OnDeny.ASK))
    assert d.verdict is Verdict.DENY


async def test_halt_and_override(reg):
    e = GateEngine(reg)
    d = await e.evaluate(Stage.ROUTE, ctx(), skill("halty", "ok"))
    assert d.halt and d.verdict is Verdict.DENY
    # skill override beats gate default
    d = await e.evaluate(Stage.ROUTE, ctx(), skill("halty", on_deny=OnDeny.DENY))
    assert not d.halt and d.verdict is Verdict.DENY
    d = await e.evaluate(Stage.ROUTE, ctx(), skill("no", on_deny=OnDeny.HALT))
    assert d.halt


async def test_concurrent(reg):
    r = GateRegistry()
    order = []

    @r.gate("a")
    async def _a(g):
        order.append("a0")
        await asyncio.sleep(0.05)
        order.append("a1")
        return True

    @r.gate("b")
    async def _b(g):
        order.append("b0")
        await asyncio.sleep(0.05)
        return True

    await GateEngine(r).evaluate(Stage.LOAD, ctx(), skill("a", "b"))
    assert order[:2] == ["a0", "b0"]


async def test_policy(reg):
    e = GateEngine(reg)
    p = Policy(allow_skills=("sk*",), deny_skills=("sk-bad",))
    assert (await e.evaluate(Stage.LOAD, ctx(policy=p), skill(name="sk"))).allowed
    d = await e.evaluate(Stage.LOAD, ctx(policy=p), skill(name="sk-bad"))
    assert d.verdict is Verdict.DENY and d.outcomes[0].gate == "policy"
    d = await e.evaluate(Stage.LOAD, ctx(policy=p), skill(name="other"))
    assert not d.allowed


async def test_preconditions(reg):
    e = GateEngine(reg)
    assert (await e.preconditions(ctx(), ["ok"])).allowed
    d = await e.preconditions(ctx(), ["ok", "halty"])
    assert d.halt and d.skill is None and d.stage is Stage.PRECONDITION


async def test_ask_lifecycle_sessions(reg):
    store = InMemoryApprovalStore()
    e = GateEngine(reg, store)
    sk = skill("asky")
    d1 = await e.evaluate(Stage.LOAD, ctx("A"), sk)
    assert d1.verdict is Verdict.PENDING
    aid = d1.outcomes[0].result.approval_id
    # second request same session: same approval, still pending
    d2 = await e.evaluate(Stage.LOAD, ctx("A"), sk)
    assert d2.outcomes[0].result.approval_id == aid
    # other session has its own approval
    dB = await e.evaluate(Stage.LOAD, ctx("B"), sk)
    assert dB.outcomes[0].result.approval_id != aid
    await store.decide(aid, granted=True, decided_by="boss")
    assert (await e.evaluate(Stage.LOAD, ctx("A"), sk)).allowed
    assert (await e.evaluate(Stage.LOAD, ctx("B"), sk)).verdict is Verdict.PENDING
    # rejection
    bid = dB.outcomes[0].result.approval_id
    await store.decide(bid, granted=False, decided_by="boss", note="too risky")
    d = await e.evaluate(Stage.LOAD, ctx("B"), sk)
    assert d.verdict is Verdict.DENY and "too risky" in d.reasons[0]


async def test_ask_without_store_denies(reg):
    d = await GateEngine(reg).evaluate(Stage.LOAD, ctx(), skill("asky"))
    assert d.verdict is Verdict.DENY


def test_registry_duplicate_and_str_mode():
    r = GateRegistry()
    r.gate("x", on_deny="ask")(lambda g: True)
    assert r.get("x").on_deny is OnDeny.ASK
    with pytest.raises(ValueError):
        r.gate("x")(lambda g: True)


async def test_sync_predicate_timeout_does_not_block_loop():
    import time

    r = GateRegistry()

    @r.gate("sync_slow")
    def _slow(g):
        time.sleep(1.0)
        return True

    e = GateEngine(r, timeout_s=0.1)
    t0 = time.monotonic()
    d = await e.evaluate(Stage.LOAD, ctx(), skill("sync_slow"))
    assert time.monotonic() - t0 < 0.6
    assert d.verdict is Verdict.DENY and "timed out" in d.reasons[0]
