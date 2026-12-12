# ruff: noqa: E501  (policy text and Dogwood log lines read better unwrapped)
"""The `dogwood` gate type (docs/policy-dogwood.md): history replay, deny plus remediation,
approval as an input, scopes, tags, fail-closed behaviour."""

from __future__ import annotations

import asyncio
import json

import pytest

from hollow.core.config import HollowConfig
from hollow.core.gates import GateRegistry
from hollow.core.types import Policy, Verdict
from hollow.policy.dogwood import register_dogwood_gates

from .dogwood_rig import (
    CLOSE,
    NO_EXFIL,
    PUBLISH,
    QUOTA,
    RELEASE,
    RUN_TESTS,
    build,
    call,
    close,
    context,
    verdicts,
)

ASK = {"on_deny": "ask", "approvers": {"min_level": "manager"}}


def quota_rig(tmp_path, stores, **cfg):
    return build(
        tmp_path, stores, {"close_quota": (QUOTA, {**ASK, **cfg})}, {CLOSE: ["close_quota"]}
    )


# -- cap, approval as an input, consumption ----------------------------------------------------


async def test_cap_then_pending_then_approved_reevaluation_consumed_once(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctx = context()
    for _ in range(3):
        assert (await rig.run(ctx, close())).allowed
    d = await rig.run(ctx, close())  # the 4th in 24h
    assert d.verdict is Verdict.PENDING and "a manager must approve" in verdicts(d)[1]
    (a,) = await rig.approvals()
    assert a.gate == "close_quota" and a.approvers.min_level == "manager"  # from the annotation
    assert not any(e.action == "approval" for e in await rig.events())  # nothing granted yet

    await rig.grant(a.id)
    approval_events = [e for e in await rig.events() if e.action == "approval"]
    assert len(approval_events) == 1
    ev = approval_events[0]  # trusted server data: the deciding principal's level, server clock
    assert ev.fields["decided_by"] == "meg" and ev.fields["decided_by_level"] == "manager"
    assert ev.fields["decided_by_rank"] == 2 and ev.ts == rig.now[0] and ev.principal == "bob"
    assert ev.call_key == a.args_digest

    d = await rig.run(ctx, close())  # fresh evaluation: the policy's own `unless` lifts the forbid
    assert d.allowed and d.consume == (a.id,)
    assert (await rig.stores.approvals.get(a.id)).consumed_at is not None

    # the approved call was recorded, and it counts: used up, the next close asks again
    closes = [e for e in await rig.events() if e.action == CLOSE and e.kind == "response"]
    assert len(closes) == 4
    again = await rig.run(ctx, close())
    assert again.verdict is Verdict.PENDING
    assert len(await rig.approvals()) == 2


async def test_the_approval_event_lifts_only_the_call_it_was_for(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctx = context()
    for _ in range(3):
        await rig.run(ctx, close(30))
    await rig.run(ctx, close(30))
    (a,) = await rig.approvals()
    await rig.grant(a.id)
    other = await rig.run(ctx, close(7))  # different arguments: a different call key
    assert other.verdict is Verdict.PENDING
    assert (await rig.stores.approvals.get(a.id)).consumed_at is None


async def test_approval_granted_but_policy_still_denies_is_final(tmp_path, stores):
    # the policy wants a DIRECTOR's approval; hollow's gate config lets managers approve
    strict = QUOTA.replace(
        'input.gate: "close_quota"',
        'input.gate: "close_quota", output.decided_by_level: "director"',
    )
    rig = build(tmp_path, stores, {"close_quota": (strict, ASK)}, {CLOSE: ["close_quota"]})
    ctx = context()
    for _ in range(3):
        await rig.run(ctx, close())
    assert (await rig.run(ctx, close())).verdict is Verdict.PENDING
    (a,) = await rig.approvals()
    await rig.grant(a.id)  # a manager grants: the approval is in the history, the policy says no
    d = await rig.run(ctx, close())
    assert d.verdict is Verdict.DENY and not d.consume  # a denial, not a new request
    assert (await rig.stores.approvals.get(a.id)).consumed_at is None
    assert len(await rig.approvals()) == 1
    assert d.outcomes[0].result.approvable is False  # re-evaluated denials are final


async def test_a_director_grant_satisfies_the_strict_policy(tmp_path, stores):
    strict = QUOTA.replace(
        'input.gate: "close_quota"',
        'input.gate: "close_quota", output.decided_by_level: "director"',
    )
    rig = build(tmp_path, stores, {"close_quota": (strict, ASK)}, {CLOSE: ["close_quota"]})
    ctx = context()
    for _ in range(4):
        await rig.run(ctx, close())
    (a,) = await rig.approvals()
    await rig.grant(a.id, by="dee", roles={"director"})
    assert (await rig.run(ctx, close())).allowed


async def test_forbid_without_the_annotation_is_never_approvable(tmp_path, stores):
    hard = QUOTA.replace('@hollow_remediation("approval")\n', "")
    hard = hard.replace('@hollow_approvers("manager")\n', "")
    rig = build(tmp_path, stores, {"close_quota": (hard, ASK)}, {CLOSE: ["close_quota"]})
    ctx = context()
    for _ in range(3):
        await rig.run(ctx, close())
    d = await rig.run(ctx, close())
    assert d.verdict is Verdict.DENY  # on_deny: ask, but nothing remedies this forbid
    assert await rig.approvals() == []


async def test_mixed_determining_forbids_are_approvable_only_if_all_are(tmp_path, stores):
    both = QUOTA + (
        '\n@id("hard_cap") forbid (principal, action == Hollow::Action::"mcp__tickets__close_stale_'
        'tickets", resource) when temporal { exists (n: Long). ((count for (t: Timepoint). where '
        '(formerly within 24h (Hollow::Action::"mcp__tickets__close_stale_tickets"::request{} '
        "&& tp(t)))) == n && n >= 4) };\n"
    )
    rig = build(tmp_path, stores, {"close_quota": (both, ASK)}, {CLOSE: ["close_quota"]})
    ctx = context()
    for _ in range(3):
        await rig.run(ctx, close())
    assert (await rig.run(ctx, close())).verdict is Verdict.DENY
    assert await rig.approvals() == []


async def test_default_deny_is_approvable_only_when_the_gate_says_so(tmp_path, stores):
    no_permit = 'forbid (principal, action == Hollow::Action::"none", resource);'
    for flag, expect in ((False, Verdict.DENY), (True, Verdict.PENDING)):
        (tmp_path / str(flag)).mkdir()
        rig = build(
            tmp_path / str(flag), stores, {"g": (no_permit, {**ASK, "requestable_by_default": flag})},
            {CLOSE: ["g"]},
        )  # fmt: skip
        d = await rig.run(context(session=f"d{flag}"), close())
        assert d.verdict is expect


async def test_annotation_approvers_override_the_gate_config(tmp_path, stores):
    pol = QUOTA.replace(
        '@hollow_approvers("manager")', '@hollow_approvers("director, role:release-manager")'
    )
    rig = build(tmp_path, stores, {"close_quota": (pol, ASK)}, {CLOSE: ["close_quota"]})
    ctx = context()
    for _ in range(4):
        await rig.run(ctx, close())
    (a,) = await rig.approvals()
    assert a.approvers.min_level == "director" and a.approvers.roles == {"release-manager"}


# -- windows, scopes ---------------------------------------------------------------------------


async def test_window_expiry_with_an_injected_clock(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctx = context()
    for _ in range(3):
        await rig.run(ctx, close())
        rig.advance(60)
    assert (await rig.run(ctx, close())).verdict is Verdict.PENDING
    rig.advance(24 * 3600 - 200)  # the first close is 86380s old: still inside 24h
    assert (await rig.run(ctx, close())).verdict is Verdict.PENDING
    rig.advance(30)  # now it is 86410s old and has aged out; two closes are left
    assert (await rig.run(ctx, close())).allowed


async def test_principal_scope_spans_sessions_and_isolates_principals(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    assert (await rig.run(context(session="a"), close())).allowed
    assert (await rig.run(context(session="b"), close())).allowed
    assert (await rig.run(context(session="c"), close())).allowed
    assert (
        await rig.run(context(session="d"), close())
    ).verdict is Verdict.PENDING  # 4th, new session
    assert (await rig.run(context("alice", "e"), close())).allowed  # another principal: fresh count


async def test_session_scope_is_per_session(tmp_path, stores):
    rig = quota_rig(tmp_path, stores, scope="session")
    for _ in range(3):
        assert (await rig.run(context(session="a"), close())).allowed
    assert (await rig.run(context(session="a"), close())).verdict is Verdict.PENDING
    assert (await rig.run(context(session="b"), close())).allowed


async def test_concurrent_burst_allows_exactly_the_cap(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctxs = [context(session=f"s{i}") for i in range(10)]
    results = await asyncio.gather(*(rig.run(c, close()) for c in ctxs))
    assert sum(d.allowed for d in results) == 3
    assert sum(d.verdict is Verdict.PENDING for d in results) == 7
    rows = [e for e in await rig.events() if e.action == CLOSE and e.kind == "request"]
    assert sorted(e.status for e in rows) == ["allowed"] * 3 + ["denied"] * 7


# -- responses versus attempts ----------------------------------------------------------------


def release_rig(tmp_path, stores):
    return build(
        tmp_path, stores,
        {"release": (RELEASE, {"scope": "session", "on_deny": "deny"})},
        {PUBLISH: ["release"]},
    )  # fmt: skip


def run_tests(**kw):
    return call(RUN_TESTS, "skills", "release_notes__run_tests", suite="unit", **kw)


def publish():
    return call(PUBLISH, "skills", "release_notes__publish_notes", version="1.0.0", notes="x")


async def test_release_publish_needs_a_passing_test_run(tmp_path, stores):
    rig = release_rig(tmp_path, stores)
    ctx = context()
    d = await rig.run(ctx, publish(), execute=False)
    assert d.verdict is Verdict.DENY and "Run the tests first" in verdicts(d)[1]
    await rig.run(ctx, run_tests(), ok=True)
    assert (await rig.run(ctx, publish(), execute=False)).allowed
    rig.advance(3601)  # the passing run is more than an hour old
    assert (await rig.run(ctx, publish(), execute=False)).verdict is Verdict.DENY


async def test_a_failing_test_run_does_not_unlock_and_a_later_failure_takes_it_back(
    tmp_path, stores
):
    rig = release_rig(tmp_path, stores)
    ctx = context()
    await rig.run(ctx, run_tests(), ok=False)  # exits non-zero: an error event, no response
    assert (await rig.run(ctx, publish(), execute=False)).verdict is Verdict.DENY
    await rig.run(ctx, run_tests(), ok=True)
    assert (await rig.run(ctx, publish(), execute=False)).allowed
    await rig.run(ctx, run_tests(), ok=False)
    assert (await rig.run(ctx, publish(), execute=False)).verdict is Verdict.DENY


async def test_a_denied_attempt_does_not_satisfy_a_response_precondition(tmp_path, stores):
    # gate run_tests too, with a policy that denies it: its (denied) request must not count as
    # the test having run, and a `request` precondition would not be satisfied by it either
    never = 'forbid (principal, action == Hollow::Action::"mcp__skills__release_notes__run_tests", resource);'
    rig = build(
        tmp_path, stores,
        {"release": (RELEASE, {"scope": "session"}), "never": (never, {"scope": "session"})},
        {PUBLISH: ["release"], RUN_TESTS: ["never"]},
    )  # fmt: skip
    ctx = context()
    assert (await rig.run(ctx, run_tests())).verdict is Verdict.DENY
    assert (await rig.run(ctx, publish(), execute=False)).verdict is Verdict.DENY
    denied = [e for e in await rig.events() if e.action == RUN_TESTS]
    assert [(e.kind, e.status) for e in denied] == [("request", "denied")]


# -- tags --------------------------------------------------------------------------------------


def exfil_rig(tmp_path, stores):
    return build(
        tmp_path, stores, {"no_exfil": (NO_EXFIL, {"scope": "session", "on_deny": "halt"})},
        {"WebFetch": ["no_exfil"], "WebSearch": ["no_exfil"]},
    )  # fmt: skip


async def test_secret_read_then_egress_halts_and_egress_before_it_is_allowed(tmp_path, stores):
    rig = exfil_rig(tmp_path, stores)
    ctx = context()
    fetch = call("WebFetch", url="https://example.com")
    assert (await rig.run(ctx, fetch)).allowed  # before any secret read
    await rig.run(ctx, call("Read", file_path="/work/notes.txt"))  # not a secret
    assert (await rig.run(ctx, fetch)).allowed
    await rig.run(ctx, call("Read", file_path="/work/app/../.env"))  # normalised: a secret
    d = await rig.run(ctx, fetch)
    assert d.verdict is Verdict.DENY and d.halt
    assert "secret was read" in verdicts(d)[1]
    assert (await rig.run(ctx, call("WebSearch", query="q"))).halt  # any egress tool
    other_session = context(session="s2")
    assert (await rig.run(other_session, fetch)).allowed  # scope: session
    by_action = {}
    for e in await rig.events():
        if e.kind == "response":
            by_action.setdefault(e.action, set()).add(e.tags)
    assert by_action == {"WebFetch": {("egress",)}, "Read": {(), ("secret",)}}


async def test_a_denied_secret_read_is_not_a_secret_read(tmp_path, stores):
    rig = exfil_rig(tmp_path, stores)
    ctx = context()
    await rig.run(ctx, call("Read", file_path="/x/.env"), execute=False)  # allowed, never ran
    assert (await rig.run(ctx, call("WebFetch", url="u"))).allowed


# -- startup and fail-closed -------------------------------------------------------------------


def config_with(tmp_path, source, **gate):
    p = tmp_path / "p.dw"
    p.write_text(source)
    return HollowConfig.model_validate(
        {"history": {"tags": {"egress": {"tools": ["WebFetch"]}}},
         "dogwood_gates": {"g": {"policy": str(p), **gate}}}
    )  # fmt: skip


def test_an_invalid_policy_refuses_to_start(tmp_path):
    cfg = config_with(tmp_path, "permit (principal, action, resource) when { nonsense ;;")
    with pytest.raises(ValueError, match="gate 'g'"):
        register_dogwood_gates(GateRegistry(), cfg)


def test_a_missing_policy_file_refuses_to_start(tmp_path):
    cfg = config_with(tmp_path, "permit (principal, action, resource);")
    (tmp_path / "p.dw").unlink()
    with pytest.raises(ValueError, match="cannot read policy"):
        register_dogwood_gates(GateRegistry(), cfg)


def test_a_window_over_the_limit_refuses_to_start(tmp_path):
    src = (
        "permit (principal, action, resource);\n"
        'forbid (principal, action == Hollow::Action::"WebFetch", resource) '
        'when temporal { formerly within 48h Hollow::Action::"WebFetch"::response{} };'
    )
    with pytest.raises(ValueError, match="invalid"):
        register_dogwood_gates(GateRegistry(), config_with(tmp_path, src))
    cfg = config_with(tmp_path, src)
    cfg.history.max_window = "7d"  # the operator raises the limit: now it starts
    register_dogwood_gates(GateRegistry(), cfg)


@pytest.mark.parametrize(
    "bad, msg",
    [
        ('@hollow_remediation("magic")\nforbid (principal, action, resource);', "not one of"),
        ('@hollow_remediation("approval")\npermit (principal, action, resource);', "belongs on a forbid"),
        ('@hollow_approvers("manager")\nforbid (principal, action, resource);', "needs @hollow_remediation"),
        ('@hollow_remediation("approval")\n@hollow_approvers("wizard")\nforbid (principal, action, resource);', "neither a level"),
    ],
)  # fmt: skip
def test_bad_annotations_refuse_to_start(tmp_path, bad, msg):
    with pytest.raises(ValueError, match=msg):
        register_dogwood_gates(GateRegistry(), config_with(tmp_path, bad))


async def test_an_evaluator_failure_is_a_system_problem_with_no_raw_text(
    tmp_path, stores, monkeypatch, caplog
):
    from hollow.policy import dogwood

    def boom(self, history, current, rec):
        raise RuntimeError("RAW-INTERNAL-DETAIL-9931 /etc/secrets")

    monkeypatch.setattr(dogwood.DogwoodRuntime, "_decide", boom)
    rig = quota_rig(tmp_path, stores)
    d = await rig.run(context(), close())
    assert d.verdict is Verdict.DENY
    text = json.dumps([verdicts(d), [o.problem.to_dict() for o in d.outcomes if o.problem]])
    assert "failed (system problem)" in text and "RAW-INTERNAL-DETAIL" not in text
    assert "RAW-INTERNAL-DETAIL" in caplog.text  # logged for the operator
    assert await rig.approvals() == []  # a broken gate cannot be bypassed by asking


async def test_a_gate_without_a_history_store_fails_closed(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    from hollow.policy.dogwood import bind_history

    bind_history(rig.registry, None)
    d = await rig.run(context(), close())
    assert d.verdict is Verdict.DENY and "system problem" in verdicts(d)[1]


# -- trust -------------------------------------------------------------------------------------


async def test_client_hints_never_reach_events_or_the_principal(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctx = context(
        policy=Policy(client_hints={"principal": "root", "subject": "root", "role": "admin",
                                    "ts": 5, "tags": ["secret"]}),
        extra={"client_hints": {"principal": "root"}},
    )  # fmt: skip
    await rig.run(ctx, close())
    evs = await rig.events()
    assert evs and {e.principal for e in evs} == {"bob"}
    blob = json.dumps([[e.principal, e.agent, e.fields, list(e.tags), e.ts] for e in evs])
    assert "root" not in blob and "admin" not in blob
    assert all(e.ts == rig.now[0] for e in evs)  # the server clock, not a caller value


async def test_only_declared_fields_are_recorded(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    c = call(CLOSE, "tickets", "close_stale_tickets", older_than_days=30, secret="hunter2",
             nested={"a": 1}, older_than_days_extra="x")  # fmt: skip
    await rig.run(context(), c)
    for e in await rig.events():
        assert set(e.fields) <= {"older_than_days"}
        assert "hunter2" not in repr(e)


async def test_trusted_subject_beats_the_claimed_name(tmp_path, stores):
    rig = quota_rig(tmp_path, stores)
    ctx = context("claimed", trusted={"subject": "real-sub"})
    await rig.run(ctx, close())
    assert {e.principal for e in await rig.events()} == {"real-sub"}


# -- parity with dogwood.replay ----------------------------------------------------------------


async def test_parity_with_dogwood_replay_on_a_shared_trace(tmp_path, stores):
    """Feeding the stored history to `dogwood.replay` as a log gives the same verdicts the gate
    gave live (the gate's own replay path is the library's authorizer; this guards the event
    conversion)."""
    import dogwood as dw

    from hollow.policy.dogwood import dw_events

    rig = quota_rig(tmp_path, stores)
    ctx = context()
    live = []
    for _ in range(5):
        live.append((await rig.run(ctx, close())).allowed)
    assert live == [True, True, True, False, False]
    rt = rig.registry.get("close_quota").predicate.runtime
    rows = await rig.events()
    last, trace = 0, []
    for e in rows:
        evs, last = dw_events(e, last, rig.recorder.field_types_for_id, rt.policy.tags)
        trace += evs
    auth = rt.policy.authorizer({CLOSE})
    again = [d["allowed"] for ev in trace if (d := auth.is_authorized(ev))]
    # denied attempts are replayed as errors (no decision), so only the allowed requests decide
    assert again == [True, True, True]
    rep = dw.replay(rt.policy.source, rt.policy.schema({CLOSE}), _to_log(trace), rt.policy.events)
    assert [v["verdict"] for v in rep["verdicts"]] == ["allow", "allow", "allow"]
    assert not rep.get("rejected")


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return json.dumps(v)


def _rec(d):
    return "{ " + ", ".join(f"{k}: {_val(v)}" for k, v in d.items()) + " }"


def _to_log(trace):
    """Dogwood `.log` text for our events (guide 12-cli.md `replay`): one timepoint per line."""
    lines = []
    for ev in trace:
        who, res = ev["principal"], ev["resource"]
        scope = f'scope(principal: {who["type"]}::"{who["id"]}", resource: {res["type"]}::"{res["id"]}")'
        ctx = f"input: {_rec(ev['context']['input'])}"
        if ev["kind"] == "request":
            now = ev["context"]["system"]["now"]["__extn"]["arg"]
            ctx += f', system: {{ now: datetime("{now}") }}'
        act = ev["action"].replace("::Action::", '::Action::"') + '"'
        body = f"input: {_rec(ev['logged']['input'])}"
        if "output" in ev["logged"]:
            body += f", output: {_rec(ev['logged']['output'])}"
        body += (
            f', callerPrincipal: {who["type"]}::"{who["id"]}"'
            f', callerResource: {res["type"]}::"{res["id"]}"'
        )
        lines.append(
            f"@{ev['timestamp']} {scope} request_context({ctx}) {act}::{ev['kind']}({body})"
        )
    return "\n".join(lines) + "\n"


async def test_usable_at_the_load_and_precondition_stages(tmp_path, stores):
    from hollow.core.types import SkillManifest

    src = (
        "permit (principal, action, resource);\n"
        'forbid (principal, action == Hollow::Action::"skill_load", resource)\n'
        'when { context.input has skill && context.input.skill == "danger" };\n'
        'forbid (principal, action == Hollow::Action::"precondition", resource)\n'
        'when temporal { formerly within 1h Hollow::Action::"skill_load"::response{} };\n'
    )
    rig = build(tmp_path, stores, {"g": (src, {})}, {})
    ctx = context()
    safe = SkillManifest("safe", "d", "s", requires=("g",))
    danger = SkillManifest("danger", "d", "s", requires=("g",))
    from hollow.core.types import Stage

    assert (await rig.engine.evaluate(Stage.LOAD, ctx, safe)).allowed
    assert not (await rig.engine.evaluate(Stage.LOAD, ctx, danger)).allowed
    assert (await rig.engine.preconditions(ctx, ["g"])).allowed  # nothing loaded yet
    await rig.recorder.record_skill_load(ctx, "safe")
    assert not (await rig.engine.preconditions(ctx, ["g"])).allowed  # a skill load is a fact
