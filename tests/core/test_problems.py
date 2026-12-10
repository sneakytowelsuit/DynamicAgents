import json

import pytest

from hollow.core import problems as P
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import (
    PROBLEM_MEDIA_TYPE,
    ApproverPolicy,
    GateResult,
    OnDeny,
    Policy,
    Principal,
    RequestContext,
    SkillManifest,
    Stage,
    Verdict,
)

BASE = "urn:hollow:problem:"


def ctx(policy=None):
    return RequestContext("s1", "r1", Principal("u"), "p", policy=policy or Policy())


def skill(*requires, on_deny=None, name="sk"):
    return SkillManifest(name=name, description="d", source="t", requires=requires, on_deny=on_deny)


def test_config_default_and_strict():
    assert HollowConfig().problems.base_uri == BASE
    assert HollowConfig(problems={"base_uri": "https://h/api/problems/"}).problems.base_uri
    with pytest.raises(ValueError):
        HollowConfig(problems={"base_uri": "x", "bogus": 1})


@pytest.mark.parametrize(
    ("base", "ref", "want"),
    [
        (BASE, "gate-denied", "urn:hollow:problem:gate-denied"),
        (BASE, "https://x.test/p", "https://x.test/p"),
        (BASE, "urn:other:thing", "urn:other:thing"),
        ("https://h/api/problems/", "net-down", "https://h/api/problems/net-down"),
        ("https://h/api/problems/", "sub/net-down", "https://h/api/problems/sub/net-down"),
        ("https://h/api/problems", "net-down", "https://h/api/problems/net-down"),
        ("https://h/api/problems/", "https://o/z", "https://o/z"),
    ],
)
def test_type_uri(base, ref, want):
    assert P.problem_type_uri(base, ref) == want


def test_http_builders_stable_titles_and_statuses():
    for slug, (title, status, _) in P.CATALOG.items():
        p = P.make(BASE, slug, detail="whatever one")
        q = P.make(BASE, slug, detail="something else")
        assert p.title == q.title == title and p.status == status
        assert p.type == BASE + slug and p.instance != q.instance
        assert p.instance.startswith("urn:uuid:")
    assert P.not_found("x").status == 404
    assert P.busy("x").extensions["retryable"] is True
    v = P.validation("bad", [{"loc": "body.x", "msg": "m"}])
    assert v.status == 422 and v.to_dict()["errors"][0]["loc"] == "body.x"
    assert P.http_problem(418, "tea").type == "about:blank"
    assert P.http_problem(418).title == "I'm a Teapot"
    assert P.http_problem(404).type == BASE + "not-found"
    assert P.internal().detail == "An unexpected error occurred."


@pytest.fixture
def reg():
    r = GateRegistry()
    r.gate("no", message="Nope")(lambda g: False)
    r.gate("halty", on_deny="halt", message="stop")(lambda g: False)
    r.gate("asky", on_deny="ask", message="need approval")(lambda g: False)

    @r.gate("boom")
    def _boom(g):
        raise RuntimeError("kaput")

    @r.gate("slow")
    async def _slow(g):
        import asyncio

        await asyncio.sleep(5)

    @r.gate("net")
    def _net(g):
        return GateResult.deny(
            "no network",
            problem_type="network-unavailable",
            extensions={
                "retry_after_s": 60,
                "retryable": True,
                "status": 200,
                "gate": "spoof",
                "approvers": "x",
                "title": "spoof",
            },
        )

    return r


async def one(reg, name, *, store=None, on_deny=None, policy=None, base=BASE):
    e = GateEngine(reg, store, timeout_s=0.05, base_uri=base)
    d = await e.evaluate(Stage.LOAD, ctx(policy), skill(name, on_deny=on_deny))
    return d, d.outcomes[0].problem


async def test_allow_has_no_problem(reg):
    reg.gate("ok")(lambda g: True)
    d, p = await one(reg, "ok")
    assert d.allowed and p is None and d.problem() is None


@pytest.mark.parametrize(
    ("gate", "slug", "status", "category", "retryable", "kw"),
    [
        ("no", "gate-denied", 403, "denied", False, {}),
        ("halty", "gate-halted", 403, "halted", False, {}),
        ("boom", "gate-error", 503, "error", False, {}),
        ("slow", "gate-timeout", 504, "timeout", True, {}),
        ("nonexistent", "gate-error", 503, "error", False, {}),
        ("boom", "gate-error", 503, "error", False, {"on_deny": OnDeny.HALT}),
    ],
)
async def test_engine_problem_per_category(reg, gate, slug, status, category, retryable, kw):
    d, p = await one(reg, gate, **kw)
    assert p.type == BASE + slug and p.status == status
    assert p.title == P.CATALOG[slug][0]
    x = p.extensions
    assert x["category"] == category and x["retryable"] is retryable
    assert x["gate"] == gate and x["skill"] == "sk" and x["stage"] == "load"
    assert x["session_id"] == "s1" and x["request_id"] == "r1"
    assert p.detail == d.reasons[0]
    assert p.instance.startswith("urn:uuid:")
    assert d.problem().type == p.type


async def test_policy_problem(reg):
    d, p = await one(reg, "no", policy=Policy(deny_skills=("sk",)))
    assert p.type == BASE + "policy-denied" and p.extensions["category"] == "policy"
    assert p.extensions["gate"] == "policy" and "denied by policy" in p.detail


async def test_approval_required_problem(reg):
    store = InMemoryApprovalStore()
    d, p = await one(reg, "asky", store=store)
    assert d.verdict is Verdict.PENDING
    assert p.type == BASE + "approval-required" and p.status == 403
    assert p.extensions["retryable"] is True
    assert p.extensions["approval_id"] == d.outcomes[0].result.approval_id
    assert p.extensions["approvers"] == {"roles": [], "min_level": "admin", "allow_self": False}


async def test_custom_approvers_in_problem():
    r = GateRegistry()
    r.gate(
        "rel",
        on_deny="ask",
        message="m",
        approvers=ApproverPolicy(frozenset({"rm"}), "director", True),
    )(lambda g: False)
    _, p = await one(r, "rel", store=InMemoryApprovalStore())
    assert p.extensions["approvers"] == {
        "roles": ["rm"],
        "min_level": "director",
        "allow_self": True,
    }


async def test_custom_type_and_reserved_members(reg):
    _, p = await one(reg, "net")
    assert p.type == BASE + "network-unavailable"
    assert p.title == "Gate 'net' failed" and p.status == 403
    d = p.to_dict()
    assert d["retry_after_s"] == 60 and d["retryable"] is True
    assert d["gate"] == "net" and d["status"] == 403 and d["title"] == "Gate 'net' failed"
    assert "approvers" not in d
    _, p2 = await one(reg, "net", base="https://h/api/problems/")
    assert p2.type == "https://h/api/problems/network-unavailable"


async def test_custom_absolute_type_passthrough():
    r = GateRegistry()
    r.gate("g")(lambda g: GateResult.deny("x", problem_type="https://ex.test/p/q"))
    _, p = await one(r, "g")
    assert p.type == "https://ex.test/p/q"


async def test_multi_failure_aggregation(reg):
    e = GateEngine(reg, timeout_s=0.05)
    d = await e.evaluate(Stage.LOAD, ctx(), skill("no", "boom", "halty"))
    p = d.problem()
    assert p.type == BASE + "gate-halted"  # halted outranks error and denied
    assert [x["gate"] for x in p.to_dict()["problems"]].count("boom") == 1
    assert len(p.to_dict()["problems"]) == 3
    d2 = await e.evaluate(Stage.LOAD, ctx(), skill("no", "boom"))
    assert d2.problem().type == BASE + "gate-error"


async def test_model_text_is_compact_and_parseable(reg):
    e = GateEngine(reg, timeout_s=0.05)
    d = await e.evaluate(Stage.LOAD, ctx(), skill("no", "boom"))
    text = P.with_problem("Skill denied.", d.problem())
    first, _, line = text.partition("\nproblem+json: ")
    assert first == "Skill denied."
    got = json.loads(line)
    assert got["type"] == BASE + "gate-error" and "instance" not in got
    assert got["problems"][0].keys() <= {"type", "gate", "detail"}
    many = await e.evaluate(Stage.LOAD, ctx(), skill("no", "boom", "halty", "nonexistent"))
    got = json.loads(P.problem_for_model(many.problem()))
    assert "problems" not in got and got["problems_count"] == 4


def test_media_type():
    assert PROBLEM_MEDIA_TYPE == "application/problem+json"


async def test_approvable_and_next_steps_per_category(reg):
    store = InMemoryApprovalStore()
    cases = [
        ("no", {}, "denied", False, "can't be approved"),
        ("halty", {}, "halted", False, "can't be approved"),
        ("boom", {}, "error", False, "system problem"),
        ("slow", {}, "timeout", False, "system problem"),
    ]
    for gate, kw, cat, appr, text in cases:
        _, p = await one(reg, gate, **kw)
        x = p.extensions
        assert x["category"] == cat and x["approvable"] is appr
        assert len(x["next_steps"]) == 1 and text in x["next_steps"][0]
    _, p = await one(reg, "no", policy=Policy(deny_skills=("sk",)))
    assert (
        p.extensions["approvable"] is False and "can't be approved" in p.extensions["next_steps"][0]
    )
    _, p = await one(reg, "asky", store=store)
    assert p.extensions["approvable"] is True
    assert p.extensions["next_steps"] == [
        "Waiting for approval from: an admin or above. You'll be notified here when it's decided."
    ]


async def test_approval_next_steps_names_roles_and_level():
    r = GateRegistry()
    r.gate(
        "rel",
        on_deny="ask",
        message="m",
        approvers=ApproverPolicy(frozenset({"release-manager"}), "director"),
    )(lambda g: False)
    _, p = await one(r, "rel", store=InMemoryApprovalStore())
    assert p.extensions["next_steps"][0].startswith(
        "Waiting for approval from: a release-manager, or a director or above."
    )
    assert P.model_headline(p).startswith(
        f"WAITING FOR APPROVAL (approval id {p.extensions['approval_id']}): awaiting approval: m."
    )


async def test_required_roles_in_halt_next_steps_and_model_text():
    from hollow.core.rbac import require_role

    r = GateRegistry()
    r.gate("on_call_role", on_deny="halt")(require_role("oncall"))
    c = RequestContext("s1", "r1", Principal("alice", name="alice", roles=("user",)), "p")
    d = await GateEngine(r).evaluate(Stage.LOAD, c, skill("on_call_role", name="prod-database"))
    p = d.problem()
    x = p.extensions
    assert x["approvable"] is False and x["required"] == {"roles": ["oncall"], "min_level": None}
    assert x["next_steps"][0].startswith(
        "This can't be approved. Only users with the role 'oncall' can do this"
    )
    assert p.detail == "Only users with the role 'oncall' can use prod-database; alice has: user."
    text = P.model_headline(p)
    assert text.startswith("BLOCKED (cannot be approved): Only users with the role 'oncall'")
    assert "approval id" not in text


async def test_gates_cannot_spoof_approvable_or_next_steps():
    r = GateRegistry()
    r.gate("g")(
        lambda g: GateResult.deny(
            "x",
            extensions={"approvable": True, "next_steps": ["hax"], "required": {"roles": ["a"]}},
        )
    )
    _, p = await one(r, "g")
    assert p.extensions["approvable"] is False and p.extensions["next_steps"] != ["hax"]
    assert p.extensions["required"] == {"roles": ["a"]}
