import pytest

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.rbac import ApprovalForbidden, can_approve, decide, require_level, require_role
from hollow.core.types import (
    ApproverPolicy,
    GateContext,
    OnDeny,
    Principal,
    RequestContext,
    RoleHierarchy,
    SkillManifest,
    Stage,
    Verdict,
)

H = RoleHierarchy()


def ctx(subject="alice", roles=("user",), session="s1"):
    return RequestContext(session, "r1", Principal(subject, roles=frozenset(roles)), "hi")


def test_hierarchy_expand_and_meets():
    assert H.expand(frozenset({"manager", "dba"})) == {"user", "senior", "manager", "dba"}
    assert H.meets({"director"}, "manager") and not H.meets({"senior"}, "manager")
    assert H.level_of({"oncall"}) is None and not H.meets({"oncall"}, "user")


def test_require_role_and_level():
    g = GateContext(Stage.LOAD, ctx(roles=("manager",)), None)
    assert require_level("senior")(g).verdict is Verdict.ALLOW
    assert require_level("director")(g).verdict is Verdict.DENY
    assert require_role("user")(g).verdict is Verdict.ALLOW  # implied by level
    r = require_role("dba")(g)
    assert r.verdict is Verdict.DENY and "dba" in r.reason
    assert r.problem_extensions["required"] == {"roles": ["dba"], "min_level": None}
    # wording must not read like a pending request
    assert r.reason.startswith("Only users with the role 'dba' can do this;")
    assert "needs" not in r.reason
    lv = require_level("director")(g)
    assert lv.problem_extensions["required"] == {"roles": [], "min_level": "director"}
    assert lv.reason.startswith("Only users at level 'director' or above can do this;")
    sk = SkillManifest(name="prod-database", description="d", source="t")
    named = require_role("oncall")(GateContext(Stage.LOAD, ctx(roles=("manager",)), sk))
    assert "can use prod-database;" in named.reason and "has:" in named.reason


async def test_ask_snapshots_approvers_and_authorizes_decision():
    reg = GateRegistry()
    pol = ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director")
    reg.gate("release_ok", on_deny=OnDeny.ASK, approvers=pol)(lambda c: False)
    store = InMemoryApprovalStore()
    eng = GateEngine(reg, store)
    skill = SkillManifest("rn", "d", "t", requires=("release_ok",))
    d = await eng.evaluate(Stage.LOAD, ctx("alice"), skill)
    assert d.verdict is Verdict.PENDING
    aid = d.outcomes[0].result.approval_id
    a = await store.get(aid)
    assert a.approvers == pol and a.requested_by == "alice"

    # requester can't self-approve, a plain manager can't, a release-manager can
    with pytest.raises(ApprovalForbidden, match="self-approval"):
        await decide(
            store, aid, Principal("alice", roles=frozenset({"admin"})), granted=True, hierarchy=H
        )
    with pytest.raises(ApprovalForbidden, match="release-manager"):
        await decide(
            store, aid, Principal("bob", roles=frozenset({"manager"})), granted=True, hierarchy=H
        )
    ok = await decide(
        store,
        aid,
        Principal("carol", roles=frozenset({"user", "release-manager"})),
        granted=True,
        hierarchy=H,
    )
    assert ok.decided_by == "carol"
    assert (await eng.evaluate(Stage.LOAD, ctx("alice"), skill)).verdict is Verdict.ALLOW
    # approval is session-scoped
    assert (await eng.evaluate(Stage.LOAD, ctx("alice", session="s2"), skill)).verdict is (
        Verdict.PENDING
    )


def test_default_approvers_admin_only():
    eng = GateEngine(GateRegistry(), InMemoryApprovalStore())
    assert eng.default_approvers == ApproverPolicy(min_level="admin")
    from hollow.core.types import Approval

    a = Approval("x", "s", None, "g", "r", "alice", approvers=eng.default_approvers)
    assert not can_approve(Principal("bob", roles=frozenset({"director"})), a, H)[0]
    assert can_approve(Principal("bob", roles=frozenset({"admin"})), a, H)[0]


def test_recipients_of_expands_levels_and_policy_recipients_match():
    from hollow.core.rbac import policy_recipients, recipients_of

    mgr = Principal("m", roles=frozenset({"manager", "oncall"}))
    assert recipients_of(mgr, H) == {
        "m", "role:oncall", "role:manager", "role:senior", "role:user",
    }  # fmt: skip
    admin = recipients_of(Principal("a", roles=frozenset({"admin"})), H)
    assert {"a", "role:admin", "role:manager"} <= admin
    assert recipients_of(Principal("n"), H) == {"n"}
    pol = ApproverPolicy(roles=frozenset({"dba", "oncall"}), min_level="manager")
    assert policy_recipients(pol) == ["role:dba", "role:manager", "role:oncall"]
    assert policy_recipients(ApproverPolicy()) == []
    # a manager-level policy reaches directors and admins through expansion
    assert set(policy_recipients(ApproverPolicy(min_level="manager"))) <= admin
