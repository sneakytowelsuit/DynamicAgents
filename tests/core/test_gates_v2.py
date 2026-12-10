"""Approvals v2 engine paths: standing approvals, scheduled grants, rejection + re-request
limits, unshared (summary under review) approvals, and that no prompt is ever stored."""

import time

from hollow.core import problems as P
from hollow.core.approvals import InMemoryApprovalStore, rerequest_status
from hollow.core.config import ApprovalsConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import (
    ApprovalState,
    ApproverPolicy,
    OnDeny,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    StandingApproval,
    Verdict,
)
from hollow.store.memory import MemoryStandingApprovalStore

MARKER = "TOPSECRET-PROMPT-MARKER-77"


def make(**cfg):
    reg = GateRegistry()
    reg.gate("rel", on_deny=OnDeny.ASK, message="needs release approval")(lambda c: False)
    approvals = InMemoryApprovalStore()
    standing = MemoryStandingApprovalStore()
    conf = ApprovalsConfig(**{"summary_review": "required", **cfg})
    eng = GateEngine(
        reg,
        approvals,
        default_approvers=ApproverPolicy(min_level="admin"),
        standing=standing,
        approvals_config=conf,
        approval_ttl_s=1000,
    )
    return eng, approvals, standing


def ctx(subject="alice", session="s1"):
    return RequestContext(session, "r1", Principal(subject), f"deploy {MARKER} now")


SKILL = SkillManifest(name="deploy", description="d", source="t", requires=("rel",))


async def go(eng, c=None):
    d = await eng.evaluate(Stage.LOAD, c or ctx(), SKILL)
    return d, d.outcomes[0]


async def test_unshared_request_asks_requester_to_review_and_sets_deadline():
    eng, store, _ = make(decision_deadline_s=500)
    t0 = time.time()
    d, o = await go(eng)
    assert d.verdict is Verdict.PENDING and o.problem is not None
    a = await store.get(o.result.approval_id)
    assert a.shared is False and a.state is ApprovalState.REQUESTED
    assert t0 + 499 < a.decision_deadline < t0 + 502
    x = o.problem.extensions
    assert x["approvable"] is True and x["next_steps"] == [
        "Review the summary and send it to approvers."
    ]
    # still unshared on the next evaluation; once released the default next step returns
    d2, o2 = await go(eng)
    assert o2.result.approval_id == a.id
    await store.update_summary(a.id, summary="s", source="model", shared=True)
    _, o3 = await go(eng)
    assert "Waiting for approval" in o3.problem.extensions["next_steps"][0]


async def test_optional_review_is_shared_at_once():
    eng, store, _ = make(summary_review="optional")
    _, o = await go(eng)
    assert (await store.get(o.result.approval_id)).shared is True


async def test_prompt_is_never_stored_on_the_approval():
    eng, store, _ = make()
    _, o = await go(eng)
    assert MARKER not in repr(await store.get(o.result.approval_id))
    assert MARKER not in repr(o.problem.to_dict())


async def test_standing_approval_auto_grants_with_real_row():
    eng, store, standing = make()
    now = time.time()
    await standing.create(
        StandingApproval("st1", "alice", "rel", None, "dave", now - 10, now + 100)
    )
    d, o = await go(eng)
    assert d.verdict is Verdict.ALLOW
    (a,) = await store.list_for_session("s1")
    assert a.state is ApprovalState.GRANTED and a.via_standing == "st1"
    assert a.decided_by == "dave" and a.note == "standing approval st1" and a.shared is True
    # other requester / other gate-skill not covered; revoked/expired not honoured
    d2, _ = await go(eng, ctx("bob", "s2"))
    assert d2.verdict is Verdict.PENDING
    await standing.revoke("st1", by="dave", at=now)
    d3, _ = await go(eng, ctx("alice", "s3"))
    assert d3.verdict is Verdict.PENDING


async def test_standing_skill_scope():
    eng, _, standing = make()
    now = time.time()
    await standing.create(
        StandingApproval("st", "alice", "rel", "other", "dave", now - 1, now + 99)
    )
    d, _ = await go(eng)
    assert d.verdict is Verdict.PENDING  # skill-scoped to a different skill


async def test_scheduled_grant_is_pending_with_problem_then_allows(monkeypatch):
    eng, store, _ = make()
    _, o = await go(eng)
    aid = o.result.approval_id
    eff = time.time() + 3600
    await store.decide(
        aid, granted=True, decided_by="dave", effective_at=eff, expires_at=eff + 1000
    )
    d, o2 = await go(eng)
    assert d.verdict is Verdict.PENDING and o2.result.approval_id == aid
    p = o2.problem
    assert p.type == f"{P.DEFAULT_BASE_URI}{P.PROBLEM_APPROVAL_SCHEDULED}"
    assert p.title == "Approval scheduled" and p.extensions["approvable"] is True
    assert p.extensions["effective_at"] == eff
    step = p.extensions["next_steps"][0]
    assert "Approved by dave" in step and "takes effect at" in step
    assert "continues automatically" in step
    # time passes: the same grant now allows
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3700)
    d2, _ = await go(eng)
    assert d2.verdict is Verdict.ALLOW


async def test_rejected_denies_with_rerequest_info():
    eng, store, _ = make(rerequest_cooldown_s=0, max_rerequests=2)
    _, o = await go(eng)
    await store.decide(o.result.approval_id, granted=False, decided_by="dave", note="not now")
    d, o2 = await go(eng)
    assert d.verdict is Verdict.DENY
    x = o2.problem.extensions
    assert x["rejected"] is True and x["can_rerequest"] is True
    assert "not now" in o2.result.reason and "Request again" in x["next_steps"][0]
    assert "cannot do it" in x["next_steps"][0]
    assert "REJECTED" in P.model_headline(o2.problem)


async def test_rejected_cooldown_and_cap():
    eng, store, _ = make(rerequest_cooldown_s=300, max_rerequests=1)
    _, o = await go(eng)
    await store.decide(o.result.approval_id, granted=False, decided_by="dave")
    _, o2 = await go(eng)
    x = o2.problem.extensions
    assert x["can_rerequest"] is False and x["rerequest_after"] > time.time() + 290
    assert "after" in x["next_steps"][0]
    # cap: one re-request already used -> cannot, and no rerequest_after
    first = (await store.list_for_session("s1"))[0]
    again = await store.request(
        session_id="s1", skill="deploy", gate="rel", reason="r", requested_by="alice",
        supersedes=first.id,
    )  # fmt: skip
    await store.decide(again.id, granted=False, decided_by="dave")
    _, o3 = await go(eng)
    x3 = o3.problem.extensions
    assert x3["can_rerequest"] is False and "rerequest_after" not in x3
    assert "cannot be requested again" in x3["next_steps"][0]


async def test_newest_requested_after_rerequest_is_pending():
    eng, store, _ = make(rerequest_cooldown_s=0)
    _, o = await go(eng)
    await store.decide(o.result.approval_id, granted=False, decided_by="dave")
    new = await store.request(
        session_id="s1", skill="deploy", gate="rel", reason="r", requested_by="alice",
        supersedes=o.result.approval_id,
    )  # fmt: skip
    d, o2 = await go(eng)
    assert d.verdict is Verdict.PENDING and o2.result.approval_id == new.id


async def test_expired_request_is_followed_by_a_new_chained_one():
    eng, store, _ = make()
    _, o = await go(eng)
    await store.expire_due(time.time() + 10**9)
    _, o2 = await go(eng)
    new = await store.get(o2.result.approval_id)
    assert new.id != o.result.approval_id and new.supersedes == o.result.approval_id


def test_rerequest_status_pure():
    assert rerequest_status([], now=0, cooldown_s=0, max_rerequests=1)[0] is False
