"""Integration: the real demo PDP with real Cedar evaluation (skipped without cedarpy)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from conftest import SK, call, config, ctx, make

from hollow.core.types import Principal, Verdict

pytest.importorskip("cedarpy")
from hollow_demo.pdp.server import CedarPdp, create_app  # noqa: E402

POLICIES = Path(__file__).resolve().parents[2] / "demo" / "policies"
KEY = "test-approval-key-0123456789abcdef"  # gitleaks:allow (test-only HMAC key)


def rig(**gate):
    app = create_app(CedarPdp(POLICIES, KEY, audience="p"))
    return make(httpx.ASGITransport(app=app), config(**gate))


BOB = Principal("bob", roles=frozenset({"user", "senior"}))
MGR = Principal("meg", roles=frozenset({"user", "senior", "manager"}))


async def test_thirty_days_is_allowed_for_anyone():
    eng, _ = rig()
    assert (await eng.evaluate_tool(ctx(BOB), SK, call(30))).verdict is Verdict.ALLOW


async def test_manager_may_close_young_tickets():
    eng, _ = rig()
    assert (await eng.evaluate_tool(ctx(MGR), SK, call(3))).verdict is Verdict.ALLOW


async def test_soft_rule_ask_approve_reevaluate_allow():
    eng, store = rig()
    d1 = await eng.evaluate_tool(ctx(BOB), SK, call(3))
    assert d1.verdict is Verdict.PENDING
    assert "manager" in d1.outcomes[0].result.reason
    await store.decide(
        d1.outcomes[0].result.approval_id, granted=True, decided_by="meg", expires_at=None
    )
    d2 = await eng.evaluate_tool(ctx(BOB), SK, call(3))
    assert d2.verdict is Verdict.ALLOW and d2.consume


async def test_approval_with_wrong_key_is_not_accepted_by_the_pdp(monkeypatch):
    eng, store = rig()
    d1 = await eng.evaluate_tool(ctx(BOB), SK, call(3))
    await store.decide(
        d1.outcomes[0].result.approval_id, granted=True, decided_by="meg", expires_at=None
    )
    monkeypatch.setenv(
        "K", "some-other-key-0123456789abcdef-xyz"
    )  # hollow now signs with a key the PDP does not know
    d2 = await eng.evaluate_tool(ctx(BOB), SK, call(3))
    assert d2.verdict is Verdict.DENY and d2.consume == ()


async def test_hard_rule_is_never_requestable_or_liftable_even_for_a_manager():
    eng, store = rig()
    for who in (BOB, MGR):
        d = await eng.evaluate_tool(ctx(who), SK, call(0))
        assert d.verdict is Verdict.DENY
    assert await store.list_for_session("s1") == []


async def test_discovery_against_the_demo_pdp():
    cfg = config()
    cfg.policy.pdps["p"].discovery = True
    cfg.policy.pdps["p"].url = "http://localhost:8302"
    app = create_app(CedarPdp(POLICIES, KEY, audience="p"))
    eng, _ = make(httpx.ASGITransport(app=app), cfg)
    assert (await eng.evaluate_tool(ctx(BOB), SK, call(30))).verdict is Verdict.ALLOW
