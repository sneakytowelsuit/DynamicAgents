"""TOOL-stage approvals through the control plane: privacy, summaries, views, continuation."""

from __future__ import annotations

import json
import time

import pytest

from hollow.core.config import ApprovalsConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.toolgate import args_digest
from hollow.core.types import (
    ApproverPolicy,
    HollowEvent,
    OnDeny,
    Principal,
    RequestContext,
    SessionRecord,
    SkillManifest,
    ToolCall,
)
from hollow.server.sessions import ControlPlane, OutboxWorker, tool_continuation
from hollow.store import open_stores

ALICE = Principal("alice", name="Alice", roles=frozenset({"user"}))
DAVE = Principal("dave", name="Dave", roles=frozenset({"director"}))
MARKER = "RAW-ARG-VALUE-MARKER-8842"
TOOL = "mcp__tickets__close_stale_tickets"


class Recorder:
    def __init__(self):
        self.calls = []

    async def summarize(self, **kw):
        self.calls.append(kw)
        return "Requests to close many stale tickets."


class Legacy:  # a pre-wave-4 summarizer: no tool keywords
    async def summarize(self, *, prompt, skill, gate, reason):
        return "legacy summary"


@pytest.fixture
async def env():
    stores = await open_stores(None)
    await stores.sessions.create(SessionRecord("s1", ALICE, "t", time.time()))
    reg = GateRegistry()
    reg.gate(
        "bulk", on_deny=OnDeny.ASK, message="needs sign-off",
        approvers=ApproverPolicy(min_level="manager"),
    )(lambda c: False)  # fmt: skip
    cfg = ApprovalsConfig(summary_review="optional")
    eng = GateEngine(reg, stores.approvals, approvals_config=cfg, tool_gates={TOOL: ("bulk",)})
    ctx = RequestContext("s1", "r1", ALICE, "please clean up")
    skill = SkillManifest("ticket-admin", "d", "t", digest="d1")
    return stores, eng, ctx, skill, cfg


async def raise_approval(env, args):
    stores, eng, ctx, skill, _ = env
    call = ToolCall(TOOL, args, args_digest(args))
    d = await eng.evaluate_tool(ctx, skill, call)
    o = d.outcomes[0]
    await stores.events.append(
        HollowEvent(
            "approval_requested",
            "s1",
            "r1",
            {
                "approval_id": o.result.approval_id,
                "skill": skill.name,
                "gate": o.gate,
                "tool": TOOL,
                "scope": "call",
                "tool_args": args,
            },
        )
    )
    return await stores.approvals.get(o.result.approval_id)


def plane(env, summarizer):
    stores, _, _, _, cfg = env
    return ControlPlane(
        stores,
        None,  # type: ignore[arg-type]
        rbac_hierarchy(),
        approvals_config=cfg,
        summarizer=summarizer,
    )


def rbac_hierarchy():
    from hollow.core.config import HollowConfig

    return HollowConfig().rbac.hierarchy()


async def test_summarizer_gets_tool_and_args_but_approver_view_never_does(env):
    a = await raise_approval(env, {"older_than_days": 90, "owner": MARKER})
    rec = Recorder()
    cp = plane(env, rec)
    await cp.ensure_summaries()
    (call,) = rec.calls
    assert call["tool"] == TOOL and call["tool_args"] == {
        "older_than_days": 90,
        "owner": MARKER,
    }
    # requester view and approver view: tool + scope, summary, but never the arguments
    mine = (await cp.session_approvals(await env[0].sessions.get("s1"), ALICE))[0]
    assert mine["tool"] == TOOL and mine["scope"] == "call" and mine["kind"] == "gate"
    assert mine["summary"] == "Requests to close many stale tickets." and mine["released"]
    theirs = await cp.inbox(DAVE)
    assert [v["id"] for v in theirs] == [a.id]
    seen = json.dumps([mine, *theirs])
    assert MARKER not in seen and "args_digest" not in seen and "tool_args" not in seen
    assert a.args_digest and a.args_digest not in seen
    assert MARKER not in repr(await env[0].approvals.get(a.id))


async def test_legacy_summarizer_still_works_for_gates_not_tools(env):
    await raise_approval(env, {"x": 1})
    cp = plane(env, Legacy())
    await cp.ensure_summaries()  # a tool approval falls back to the template, never crashes
    (a,) = await env[0].approvals.list_for_session("s1")
    assert a.summary and TOOL in a.summary


async def test_tool_scope_view(env):
    stores, eng, ctx, skill, _ = env
    eng.registry.get("bulk")  # sanity
    a = await raise_approval(env, {})
    assert a.args_digest  # call scope today; tool-scope has none
    from dataclasses import replace

    only_tool = replace(a, args_digest=None)
    stores.approvals._approvals[a.id] = only_tool  # type: ignore[attr-defined]
    cp = plane(env, Recorder())
    v = (await cp.session_approvals(await stores.sessions.get("s1"), ALICE))[0]
    assert v["scope"] == "tool"


async def test_rerequest_keeps_tool_and_args_binding(env):
    stores = env[0]
    a = await raise_approval(env, {"d": 1})
    cp = plane(env, Recorder())
    await cp.ensure_summaries()
    await stores.approvals.decide(a.id, granted=False, decided_by="dave", note="no")
    cp.cfg = ApprovalsConfig(summary_review="optional", rerequest_cooldown_s=0)
    v = await cp.rerequest(ALICE, a.id, "needed for the audit")
    new = await stores.approvals.get(v["id"])
    assert (new.tool, new.args_digest, new.supersedes) == (TOOL, a.args_digest, a.id)
    assert v["tool"] == TOOL and v["scope"] == "call"
    # the chain finds the original args for a re-summary
    assert await cp._tool_args_for(new) == {"d": 1}


async def test_continuation_tells_the_model_to_retry_that_call(env):
    stores = env[0]
    a = await raise_approval(env, {"d": 1})
    worker = OutboxWorker(stores, None)  # type: ignore[arg-type]
    await stores.approvals.decide(a.id, granted=True, decided_by="dave")
    text = await worker.continuation_prompt(a.id, {"decided_by_name": "Dave"})
    assert TOOL in text and "granted by Dave" in text
    assert "exactly the same arguments" in text and "Retry" in text

    b = await raise_approval(env, {"d": 2})
    await stores.approvals.decide(b.id, granted=False, decided_by="dave", note="too broad")
    text = await worker.continuation_prompt(b.id, {"decided_by_name": "Dave"})
    assert "rejected by Dave (too broad)" in text and "Do not retry" in text


def test_tool_scope_continuation_text():
    from hollow.core.types import Approval, ApprovalState

    a = Approval(
        id="i", session_id="s", skill="k", gate="g", reason="r", requested_by="u",
        state=ApprovalState.GRANTED, tool="Bash", args_digest=None,
    )  # fmt: skip
    t = tool_continuation(a, "Dave")
    assert "Bash" in t and "Retry that tool call" in t and "exactly" not in t


# ------------------------------------------------ operator-declared call details


async def test_declared_fields_visible_verbatim_undeclared_and_prompt_hidden(env):
    env[1].approver_fields = {TOOL: ("older_than_days", "project", "absent")}
    args = {"older_than_days": 90, "project": "ALPHA", "owner": MARKER}
    a = await raise_approval(env, args)
    assert a.call_details == {"older_than_days": 90, "project": "ALPHA"}
    cp = plane(env, Recorder())
    await cp.ensure_summaries()
    (theirs,) = await cp.inbox(DAVE)
    assert theirs["call_details"] == {"older_than_days": 90, "project": "ALPHA"}
    seen = json.dumps(theirs)
    assert MARKER not in seen and "please clean up" not in seen and "tool_args" not in seen


async def test_requester_editing_summary_does_not_change_details(env):
    env[1].approver_fields = {TOOL: ("older_than_days",)}
    a = await raise_approval(env, {"older_than_days": 90})
    cp = plane(env, Recorder())
    await cp.ensure_summaries()
    v = await cp.update_summary(ALICE, a.id, "Only closes 1 ticket, honest", share=True)
    assert v["summary"] == "Only closes 1 ticket, honest" and v["summary_source"] == "requester"
    assert v["call_details"] == {"older_than_days": 90}
    assert (await env[0].approvals.get(a.id)).call_details == {"older_than_days": 90}


async def test_no_declared_fields_means_no_details(env):
    a = await raise_approval(env, {"older_than_days": 90})
    assert a.call_details is None
    (v,) = await plane(env, Recorder()).inbox(DAVE)
    assert v["call_details"] is None


async def test_huge_values_are_truncated(env):
    env[1].approver_fields = {TOOL: ("body",)}
    a = await raise_approval(env, {"body": "x" * 5000})
    assert len(a.call_details["body"]) < 700 and "truncated" in a.call_details["body"]


async def test_rerequest_keeps_details(env):
    env[1].approver_fields = {TOOL: ("older_than_days",)}
    a = await raise_approval(env, {"older_than_days": 7})
    cp = plane(env, Recorder())
    await cp.ensure_summaries()
    await env[0].approvals.decide(a.id, granted=False, decided_by="dave", note="no")
    cp.cfg = ApprovalsConfig(summary_review="optional", rerequest_cooldown_s=0)
    v = await cp.rerequest(ALICE, a.id, "again")
    assert v["call_details"] == {"older_than_days": 7}
