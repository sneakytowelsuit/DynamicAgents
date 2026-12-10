"""Approvals v2 over HTTP: summaries and privacy, re-request, scheduling, snooze/extend,
notifications and standing approvals. Every new endpoint is checked as requester, eligible
approver and outsider."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from .conftest import Server, wait_for
from .test_api import events, new_session, say, types

MARKER = "ZXQ-PRIVATE-MARKER-4471"


def ask(c, sid, prompt=f"please deploy {MARKER} to prod"):
    say(c, sid, prompt)
    wait_for(lambda: "done" in types(c, sid))


def approvals(c, sid):
    return c.get(f"/api/sessions/{sid}/approvals").json()


def open_request(alice, title="t", share=True, prompt=f"please deploy {MARKER} to prod"):
    sid = new_session(alice, title)
    ask(alice, sid, prompt)
    (a,) = approvals(alice, sid)
    if share:
        r = alice.patch(f"/api/approvals/{a['id']}/summary", json={"share": True})
        assert r.status_code == 200, r.text
        a = r.json()
    return sid, a


def decide(c, aid, granted=True, **kw):
    return c.post(f"/api/approvals/{aid}/decision", json={"granted": granted, **kw})


def problem_type(r) -> str:
    return r.json()["type"].rsplit(":", 1)[-1]


# ---------------------------------------------------------------- privacy + summary


def test_approvers_never_see_the_prompt(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    bob = server.client("bob", "release-manager")
    sid, a = open_request(alice, "Ship it")
    aid = a["id"]
    assert MARKER not in json.dumps(a) and "prompt_excerpt" not in a
    seen: list[object] = [
        dave.get("/api/approvals").json(),
        bob.get("/api/approvals?state=requested").json(),
        dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": time.time() + 99}).json(),
        dave.get("/api/notifications").json(),
        dave.get("/api/standing-approvals?scope=mine").json(),
    ]
    (item,) = seen[0]  # type: ignore[misc]
    assert item["summary"] and item["requested_by_name"] == "alice"
    assert item["skill"] == "deploy-prod" and item["gate"] == "release_ok"
    assert "session_title" not in item and "prompt_excerpt" not in item
    seen.append(decide(dave, aid, note="ok").json())
    assert MARKER not in json.dumps(seen)
    # the prompt stays in the owner-only event log; approvers cannot read the session
    assert dave.get(f"/api/sessions/{sid}").status_code == 404
    assert dave.get(f"/api/sessions/{sid}/events").status_code == 404
    assert MARKER in json.dumps(events(alice, sid))  # still there for the owner
    # ...and the requester's own approval payloads don't carry it either
    assert MARKER not in json.dumps(approvals(alice, sid))


def test_unreviewed_approval_is_invisible_to_approvers(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    _, a = open_request(alice, share=False)
    aid = a["id"]
    assert a["shared"] is False and a["needs_review"] is True and a["summary"]
    assert a["summary_source"] == "template" and "deploy-prod" in a["summary"]
    assert dave.get("/api/approvals").json() == []
    for method, path, body in [
        ("post", f"/api/approvals/{aid}/decision", {"granted": True}),
        ("post", f"/api/approvals/{aid}/reminder", {"remind_at": time.time() + 60}),
        ("post", f"/api/approvals/{aid}/extend", {"deadline": time.time() + 600}),
    ]:
        assert getattr(dave, method)(path, json=body).status_code == 404, path
    assert [x["id"] for x in alice.get("/api/approvals").json()] == [aid]  # requester sees it


def test_summary_endpoint_authorization_and_validation(server: Server):
    alice, dave, eve = (
        server.client("alice"),
        server.client("dave", "director"),
        server.client("eve"),
    )
    _, a = open_request(alice, share=False)
    aid = a["id"]
    body = {"summary": "Wants to roll out a release.", "share": True}
    # only the requester: other users and even eligible approvers get 404
    assert dave.patch(f"/api/approvals/{aid}/summary", json=body).status_code == 404
    assert eve.patch(f"/api/approvals/{aid}/summary", json=body).status_code == 404
    assert server.client().patch(f"/api/approvals/{aid}/summary", json=body).status_code == 401
    assert (
        alice.patch(
            f"/api/approvals/{aid}/summary", json={"summary": " ", "share": True}
        ).status_code
        == 422
    )
    assert (
        alice.patch(
            f"/api/approvals/{aid}/summary", json={"summary": "x" * 501, "share": True}
        ).status_code
        == 422
    )
    r = alice.patch(f"/api/approvals/{aid}/summary", json=body)
    assert r.status_code == 200
    v = r.json()
    assert v["summary"] == body["summary"] and v["summary_source"] == "requester"
    assert v["shared"] is True and v["needs_review"] is False
    (item,) = dave.get("/api/approvals").json()
    assert item["summary"] == body["summary"]
    # editable until decided, and can be withdrawn from approvers
    assert (
        alice.patch(f"/api/approvals/{aid}/summary", json={"share": False}).json()["shared"]
        is False
    )
    assert dave.get("/api/approvals").json() == []
    alice.patch(f"/api/approvals/{aid}/summary", json={"share": True})
    assert decide(dave, aid).status_code == 200
    assert alice.patch(f"/api/approvals/{aid}/summary", json=body).status_code == 409


@pytest.mark.parametrize("approvals_cfg", [{"summary_review": "optional"}])
def test_optional_review_shares_at_once(server: Server, approvals_cfg):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid = new_session(alice)
    ask(alice, sid)
    (a,) = approvals(alice, sid)
    assert a["shared"] is True and a["summary"]
    assert [x["id"] for x in dave.get("/api/approvals").json()] == [a["id"]]
    # and stays editable afterwards
    r = alice.patch(f"/api/approvals/{a['id']}/summary", json={"summary": "Edited.", "share": True})
    assert r.json()["summary"] == "Edited."


# ---------------------------------------------------------------- re-request


def reject_and_wait(dave, alice, sid, aid):
    n = len(events(alice, sid))
    assert decide(dave, aid, False, note="nope").status_code == 200
    wait_for(lambda: "done" in types(alice, sid)[n:])


def test_rerequest_flow_and_authorization(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    bob = server.client("bob", "release-manager")
    sid, a = open_request(alice)
    aid = a["id"]
    # not rejected yet
    assert alice.post(f"/api/approvals/{aid}/rerequest", json={}).status_code == 409
    reject_and_wait(dave, alice, sid, aid)
    rejected = next(x for x in approvals(alice, sid) if x["id"] == aid)
    assert rejected["state"] == "rejected" and rejected["rerequest"]["can"] is True
    # the rejection is final for approvers; only the requester can ask again
    assert decide(dave, aid).status_code == 409
    for other in (dave, bob, server.client("eve")):
        assert other.post(f"/api/approvals/{aid}/rerequest", json={}).status_code == 404
    assert server.client().post(f"/api/approvals/{aid}/rerequest", json={}).status_code == 401

    r = alice.post(f"/api/approvals/{aid}/rerequest", json={"justification": "It is urgent"})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["id"] != aid and new["supersedes"] == aid and new["state"] == "requested"
    assert (
        new["justification"] == "It is urgent" and new["summary"] and MARKER not in json.dumps(new)
    )
    assert new["shared"] is False and new["needs_review"] is True  # summary_review: required
    assert [c["id"] for c in new["chain"]] == [aid] and new["chain"][0]["state"] == "rejected"
    assert dave.get("/api/approvals").json() == []  # not released yet
    old = next(x for x in approvals(alice, sid) if x["id"] == aid)
    assert old["rerequest"]["can"] is False  # already requested again
    assert alice.post(f"/api/approvals/{aid}/rerequest", json={}).status_code == 409

    alice.patch(f"/api/approvals/{new['id']}/summary", json={"share": True})
    (item,) = dave.get("/api/approvals").json()
    assert item["id"] == new["id"] and item["justification"] == "It is urgent"
    assert item["chain"][0]["decided_by"] == "dave" and MARKER not in json.dumps(item)
    # the gate now waits on the new approval instead of denying; approving resumes the session
    n = len(events(alice, sid))
    assert decide(dave, new["id"]).status_code == 200
    wait_for(lambda: "skill_loaded" in types(alice, sid)[n:])


@pytest.mark.parametrize("approvals_cfg", [{"rerequest_cooldown_s": 300.0}])
def test_rerequest_cooldown_is_a_409_problem_with_retry_after(server: Server, approvals_cfg):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid, a = open_request(alice)
    reject_and_wait(dave, alice, sid, a["id"])
    r = alice.post(f"/api/approvals/{a['id']}/rerequest", json={})
    assert r.status_code == 409 and problem_type(r) == "rerequest-limited"
    body = r.json()
    assert 0 < body["retry_after_s"] <= 300 and r.headers["retry-after"] == str(
        body["retry_after_s"]
    )
    view = next(x for x in approvals(alice, sid) if x["id"] == a["id"])["rerequest"]
    assert view["can"] is False and view["after"] > time.time() and view["cooldown_s"] == 300


@pytest.mark.parametrize("approvals_cfg", [{"rerequest_cooldown_s": 0.0, "max_rerequests": 1}])
def test_rerequest_cap(server: Server, approvals_cfg):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid, a = open_request(alice)
    reject_and_wait(dave, alice, sid, a["id"])
    new = alice.post(f"/api/approvals/{a['id']}/rerequest", json={}).json()
    alice.patch(f"/api/approvals/{new['id']}/summary", json={"share": True})
    reject_and_wait(dave, alice, sid, new["id"])
    r = alice.post(f"/api/approvals/{new['id']}/rerequest", json={})
    assert r.status_code == 409 and problem_type(r) == "rerequest-limited"
    assert "retry_after_s" not in r.json() and "limit" in r.json()["detail"]


@pytest.mark.parametrize("approvals_cfg", [{"decision_deadline_s": 0.5, "rerequest_cooldown_s": 0}])
def test_decision_deadline_expires_and_can_be_requested_again(server: Server, approvals_cfg):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid, a = open_request(alice)
    wait_for(
        lambda: next(x for x in approvals(alice, sid) if x["id"] == a["id"])["state"] == "expired"
    )
    assert decide(dave, a["id"]).status_code in (404, 409)  # no longer open
    assert dave.get("/api/approvals").json() == []
    assert any(
        e["type"] == "approval_decided" and e["data"]["state"] == "expired"
        for e in events(alice, sid)
    )
    r = alice.post(f"/api/approvals/{a['id']}/rerequest", json={"justification": "again"})
    assert r.status_code == 200 and r.json()["supersedes"] == a["id"]


# ---------------------------------------------------------------- scheduling


def test_grant_effective_later_resumes_automatically(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid, a = open_request(alice)
    aid = a["id"]
    eff = datetime.fromtimestamp(time.time() + 1.5, UTC).isoformat()
    n = len(events(alice, sid))
    r = decide(dave, aid, effective_at=eff, valid_for_s=3600)
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["state"] == "granted" and v["scheduled"] is True and v["effective_at"] > time.time()
    assert abs(v["expires_at"] - (v["effective_at"] + 3600)) < 1  # validity starts at effective_at
    mine = next(x for x in approvals(alice, sid) if x["id"] == aid)
    assert mine["scheduled"] is True
    dec = next(e for e in events(alice, sid)[n:] if e["type"] == "approval_decided")
    assert dec["data"]["scheduled"] is True and dec["data"]["effective_at"] == v["effective_at"]
    assert "skill_loaded" not in types(alice, sid)[n:]  # not before effective_at
    wait_for(lambda: "skill_loaded" in types(alice, sid)[n:], timeout=8)
    assert time.time() >= v["effective_at"]
    assert next(x for x in approvals(alice, sid) if x["id"] == aid)["scheduled"] is False


def test_decision_time_validation(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    _, a = open_request(alice)
    aid = a["id"]
    for bad in (
        {"effective_at": time.time() - 100},
        {"effective_at": "not a time"},
        {"effective_at": time.time() + 10**9},
        {"valid_for_s": 0},
        {"valid_for_s": 10**9},
        {"auto_approve_s": 10**9},
    ):
        r = decide(dave, aid, **bad)
        assert r.status_code == 422 and problem_type(r) == "validation-error", bad
    assert decide(dave, aid, False, auto_approve_s=60).status_code == 422  # only for grants
    assert alice.get("/api/approvals").json()[0]["state"] == "requested"  # nothing was decided
    assert decide(dave, aid, effective_at=str(time.time() + 3600)).json()["scheduled"] is True


# ---------------------------------------------------------------- snooze, extend, notifications


def test_snooze_notifies_only_that_approver(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    bob, eve = server.client("bob", "release-manager"), server.client("eve", "senior")
    sid, a = open_request(alice)
    aid = a["id"]
    soon = time.time() + 0.4
    # requester and non-approvers cannot snooze; anonymous is 401
    assert alice.post(f"/api/approvals/{aid}/reminder", json={"remind_at": soon}).status_code == 403
    assert eve.post(f"/api/approvals/{aid}/reminder", json={"remind_at": soon}).status_code == 403
    assert (
        server.client().post(f"/api/approvals/{aid}/reminder", json={"remind_at": soon}).status_code
        == 401
    )
    assert (
        dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": time.time() - 5}).status_code
        == 422
    )
    assert (
        dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": "soon"}).status_code == 422
    )
    r = dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": soon})
    assert r.status_code == 200 and r.json()["warning"] is None and r.json()["remind_at"] == soon
    mine = next(x for x in dave.get("/api/approvals").json() if x["id"] == aid)
    assert mine["my_reminder_at"] == soon  # the UI shows it as snoozed
    assert (
        next(x for x in bob.get("/api/approvals").json() if x["id"] == aid)["my_reminder_at"]
        is None
    )
    wait_for(lambda: bool(dave.get("/api/notifications").json()), timeout=6)
    (note,) = dave.get("/api/notifications").json()
    assert note["type"] == "reminder" and note["approval_id"] == aid and note["summary"]
    assert MARKER not in json.dumps(note)
    for other in (alice, bob, eve):
        assert other.get("/api/notifications").json() == []
    assert server.client().get("/api/notifications").status_code == 401
    assert dave.delete("/api/notifications").json() == {"cleared": 1}
    assert dave.get("/api/notifications?unread=1").json() == []  # read, not deleted
    assert dave.get("/api/notifications").json()[0]["read_at"] is not None
    assert dave.get("/api/approvals").json()[0]["my_reminder_at"] is None  # delivered once


def test_reminder_after_deadline_warns_and_extend_fixes_it(server: Server):
    alice, dave, eve = (
        server.client("alice"),
        server.client("dave", "director"),
        server.client("eve"),
    )
    sid, a = open_request(alice)
    aid = a["id"]
    deadline = a["decision_deadline"]
    assert deadline and deadline > time.time() + 6 * 86400
    r = dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": deadline + 3600})
    w = r.json()["warning"]
    assert r.status_code == 200 and w["code"] == "reminder-after-deadline"
    assert w["decision_deadline"] == deadline and w["suggested_deadline"] > deadline
    # extend: eligible approvers only, later only, capped
    ext = f"/api/approvals/{aid}/extend"
    assert alice.post(ext, json={"deadline": deadline + 100}).status_code == 403
    assert eve.post(ext, json={"deadline": deadline + 100}).status_code == 403
    assert server.client().post(ext, json={"deadline": deadline + 100}).status_code == 401
    assert dave.post(ext, json={"deadline": deadline - 10}).status_code == 422
    assert dave.post(ext, json={"deadline": time.time() + 10**9}).status_code == 422
    r = dave.post(ext, json={"deadline": w["suggested_deadline"]})
    assert r.status_code == 200 and r.json()["decision_deadline"] == w["suggested_deadline"]
    # recorded on the session's stream for the requester
    (ev,) = [e for e in events(alice, sid) if e["type"] == "approval_extended"]
    assert (
        ev["data"]["extended_by"] == "dave"
        and ev["data"]["decision_deadline"] == w["suggested_deadline"]
    )
    assert decide(dave, aid).status_code == 200
    assert dave.post(ext, json={"deadline": w["suggested_deadline"] + 1}).status_code == 409
    assert (
        dave.post(f"/api/approvals/{aid}/reminder", json={"remind_at": time.time() + 9}).status_code
        == 409
    )


# ---------------------------------------------------------------- standing approvals


def make_standing(c, **kw):
    body = {"requester": "alice", "gate": "release_ok", "duration_s": 3600, **kw}
    return c.post("/api/standing-approvals", json=body)


def test_standing_creation_authorization_and_validation(server: Server):
    alice = server.client("alice")
    dave, eve = server.client("dave", "director"), server.client("eve", "senior")
    server.client("bob", "release-manager").get("/api/me")
    # alice must be known (she authenticated above via open_request / get)
    alice.get("/api/me")
    assert server.client().post("/api/standing-approvals", json={}).status_code == 401
    assert make_standing(alice).status_code == 403  # not an approver (and would be self)
    assert make_standing(eve).status_code == 403  # senior does not meet the gate's policy
    assert make_standing(dave, requester="dave").status_code == 403  # allow_self is false
    for bad in (
        {"requester": "ghost"},
        {"gate": "no_such_gate"},
        {"duration_s": 10**10},
        {"duration_s": -5},
        {"ends_at": time.time() + 600},  # both duration_s and ends_at
        {"duration_s": None},  # neither
        {"ends_at": time.time() - 5, "duration_s": None},
    ):
        r = make_standing(dave, **bad)
        assert r.status_code == 422 and problem_type(r) == "validation-error", bad
    r = make_standing(dave, note="release week")
    assert r.status_code == 201, r.text
    s = r.json()
    assert (s["requester"], s["gate"], s["created_by"], s["active"]) == (
        "alice",
        "release_ok",
        "dave",
        True,
    )
    assert s["skill"] is None and s["note"] == "release week" and s["ends_at"] > time.time() + 3500
    # by name / until a timestamp
    assert (
        make_standing(
            dave, requester="ALICE", duration_s=None, ends_at=time.time() + 90
        ).status_code
        == 201
    )


def test_standing_list_and_revoke_authorization(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    erin, root = server.client("erin", "release-manager"), server.client("root", "admin")
    alice.get("/api/me")
    sid = make_standing(dave).json()["id"]
    assert [s["id"] for s in dave.get("/api/standing-approvals").json()] == [sid]
    assert erin.get("/api/standing-approvals").json() == []  # "mine" means created by me
    assert [s["id"] for s in alice.get("/api/standing-approvals?scope=covering").json()] == [sid]
    assert alice.get("/api/standing-approvals").json() == []
    assert dave.get("/api/standing-approvals?scope=all").status_code == 403  # admins only
    assert [s["id"] for s in root.get("/api/standing-approvals?scope=all").json()] == [sid]
    assert dave.get("/api/standing-approvals?scope=bogus").status_code == 422
    # revoke: creator or admin only
    for who in (alice, erin):
        assert who.delete(f"/api/standing-approvals/{sid}").status_code == 403
    assert server.client().delete(f"/api/standing-approvals/{sid}").status_code == 401
    assert dave.delete("/api/standing-approvals/nope").status_code == 404
    r = dave.delete(f"/api/standing-approvals/{sid}")
    assert r.status_code == 200 and r.json()["revoked_by"] == "dave" and r.json()["active"] is False
    assert dave.get("/api/standing-approvals").json() == []  # active only by default
    assert len(dave.get("/api/standing-approvals?include_inactive=true").json()) == 1
    other = make_standing(dave).json()["id"]
    assert root.delete(f"/api/standing-approvals/{other}").status_code == 200  # admin override


def test_standing_approval_auto_grants_and_revocation_stops_it(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    alice.get("/api/me")
    st = make_standing(dave).json()
    sid = new_session(alice)
    ask(alice, sid)
    assert "skill_loaded" in types(alice, sid) and "approval_requested" not in types(alice, sid)
    (a,) = approvals(alice, sid)
    assert a["state"] == "granted" and a["via_standing"] == st["id"] and a["decided_by"] == "dave"
    assert a["note"] == f"standing approval {st['id']}"
    assert dave.get("/api/approvals").json() == []  # nothing for the approver to do
    # requests that began before the standing approval are not affected: bob has none
    bob = server.client("bob")
    bsid = new_session(bob)
    ask(bob, bsid)
    assert approvals(bob, bsid)[0]["state"] == "requested"
    dave.delete(f"/api/standing-approvals/{st['id']}")
    sid2 = new_session(alice)
    ask(alice, sid2)
    assert approvals(alice, sid2)[0]["state"] == "requested"


def test_approve_and_auto_approve_creates_a_standing_approval(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    sid, a = open_request(alice)
    r = decide(dave, a["id"], auto_approve_s=3600)
    assert r.status_code == 200 and r.json()["standing_id"]
    (s,) = dave.get("/api/standing-approvals").json()
    assert (
        s["id"] == r.json()["standing_id"]
        and s["requester"] == "alice"
        and s["gate"] == "release_ok"
    )
    sid2 = new_session(alice)
    ask(alice, sid2)
    assert approvals(alice, sid2)[0]["via_standing"] == s["id"]
