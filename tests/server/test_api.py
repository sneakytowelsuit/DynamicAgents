from __future__ import annotations

import json

from .conftest import Server, wait_for


def events(c, sid):
    return c.get(f"/api/sessions/{sid}").json()["events"]


def types(c, sid):
    return [e["type"] for e in events(c, sid)]


def new_session(c, title="t"):
    return c.post("/api/sessions", json={"title": title}).json()["id"]


def say(c, sid, prompt):
    r = c.post(f"/api/sessions/{sid}/messages", json={"prompt": prompt})
    assert r.status_code == 202, r.text
    return r.json()["request_id"]


def test_health_and_auth(server: Server):
    anon = server.client()
    assert anon.get("/healthz").json()["status"] == "ok"
    assert anon.get("/api/me").status_code == 401
    me = server.client("dave", "director").get("/api/me").json()
    assert me["subject"] == "dave" and me["level"] == "director"
    assert {"user", "senior", "manager", "director"} <= set(me["roles"])
    skills = server.client("dave").get("/api/skills").json()
    assert skills == [
        {
            "name": "deploy-prod",
            "description": "Deploy to production.",
            "source": "local",
            "origin": None,
            "requires": ["release_ok"],
            "on_deny": "ask",
        }
    ]


def test_ownership_isolation(server: Server):
    alice, bob = server.client("alice"), server.client("bob")
    sid = new_session(alice)
    say(alice, sid, "hi")
    assert bob.get("/api/sessions").json() == []
    assert len(alice.get("/api/sessions").json()) == 1
    for method, path in [
        ("get", f"/api/sessions/{sid}"),
        ("get", f"/api/sessions/{sid}/events"),
        ("get", f"/api/sessions/{sid}/approvals"),
    ]:
        assert getattr(bob, method)(path).status_code == 404
    assert bob.post(f"/api/sessions/{sid}/messages", json={"prompt": "x"}).status_code == 404


def test_turn_emits_user_prompt_first_and_409_while_running(server: Server):
    c = server.client("alice")
    sid = new_session(c)
    say(c, sid, "slow please")
    r = c.post(f"/api/sessions/{sid}/messages", json={"prompt": "again"})
    assert r.status_code == 409
    server.adapter.release.set()
    wait_for(lambda: "done" in types(c, sid))
    evs = events(c, sid)
    assert evs[0]["type"] == "user_prompt"
    assert evs[0]["data"] == {"prompt": "slow please", "principal": "alice", "continuation": False}
    assert [e["seq"] for e in evs] == list(range(1, len(evs) + 1))
    say(c, sid, "next")  # idle again right after done


def read_sse(c, sid, last_id=None, until="done"):
    headers = {"Last-Event-ID": str(last_id)} if last_id is not None else {}
    got = []
    with c.stream("GET", f"/api/sessions/{sid}/events", headers=headers) as r:
        assert r.status_code == 200
        eid = etype = None
        for line in r.iter_lines():
            if line.startswith("id: "):
                eid = int(line[4:])
            elif line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: "):
                payload = json.loads(line[6:])
                assert payload["seq"] == eid and payload["type"] == etype
                got.append(payload)
                if etype == until:
                    break
    return got


def test_sse_replay_with_last_event_id(server: Server):
    c = server.client("alice")
    sid = new_session(c)
    say(c, sid, "hello")
    wait_for(lambda: "done" in types(c, sid))
    full = read_sse(c, sid)
    assert [e["seq"] for e in full] == list(range(1, len(full) + 1))
    resumed = read_sse(c, sid, last_id=2)
    assert [e["seq"] for e in resumed] == [e["seq"] for e in full][2:]
    # live tail: connect first, then a new turn streams in
    n = len(full)
    say(c, sid, "second")
    live = read_sse(c, sid, last_id=n)
    assert live[0]["seq"] == n + 1 and live[0]["type"] == "user_prompt"


def pending_approval(c, sid, share=True):
    say(c, sid, "please deploy")
    wait_for(lambda: "done" in types(c, sid))
    (a,) = c.get(f"/api/sessions/{sid}/approvals").json()
    assert a["state"] == "requested"
    if share:  # summary_review: required, so the requester releases it to approvers
        r = c.patch(f"/api/approvals/{a['id']}/summary", json={"share": True})
        assert r.status_code == 200, r.text
        a = r.json()
    return a


def test_approval_rules_and_auto_resume(server: Server):
    alice = server.client("alice", "user")
    sid = new_session(alice, "Ship it")
    a = pending_approval(alice, sid, share=False)
    aid = a["id"]
    assert a["needs_review"] is True and a["summary"]
    dave0 = server.client("dave", "director")
    assert dave0.get("/api/approvals").json() == []  # unreviewed: invisible to approvers
    assert dave0.post(f"/api/approvals/{aid}/decision", json={"granted": True}).status_code == 404
    r = alice.patch(f"/api/approvals/{aid}/summary", json={"share": True})
    a = r.json()

    # requester sees it but cannot decide it themselves
    assert a["can_decide"] is False and "self-approval" in a["why"]
    r = alice.post(f"/api/approvals/{aid}/decision", json={"granted": True})
    assert r.status_code == 403 and "self-approval" in r.json()["detail"]

    # wrong role/level
    eve = server.client("eve", "senior")
    assert eve.get("/api/approvals").json() == []  # not requester, not eligible: invisible
    r = eve.post(f"/api/approvals/{aid}/decision", json={"granted": True})
    assert r.status_code == 403 and "release-manager" in r.json()["detail"]
    assert server.client("bob", "release-manager").get("/api/approvals").json()  # role works

    # requester's own inbox lists it; the eligible director sees context + can_decide
    assert [x["id"] for x in alice.get("/api/approvals").json()] == [aid]
    dave = server.client("dave", "director")
    (item,) = dave.get("/api/approvals?state=requested").json()
    assert item["can_decide"] is True and "session_title" not in item
    assert "prompt_excerpt" not in item and "please deploy" not in json.dumps(item)

    n = len(events(alice, sid))
    r = dave.post(f"/api/approvals/{aid}/decision", json={"granted": True, "note": "ok"})
    assert r.status_code == 200 and r.json()["state"] == "granted"
    assert dave.post(f"/api/approvals/{aid}/decision", json={"granted": True}).status_code == 409

    wait_for(lambda: types(alice, sid)[n:].count("done") == 1)
    new = events(alice, sid)[n:]
    assert new[0]["type"] == "approval_decided"
    assert new[0]["data"]["granted"] is True and new[0]["data"]["decided_by"] == "dave"
    up = new[1]
    assert up["type"] == "user_prompt" and up["data"]["continuation"] is True
    assert up["data"]["principal"] == "alice"  # resumed as the owner, not the approver
    assert "granted by dave" in up["data"]["prompt"]
    loaded = next(e for e in new if e["type"] == "skill_loaded")
    assert loaded["data"]["principal"] == "alice"


def test_rejection_is_reported_without_running_the_model(server: Server):
    alice = server.client("alice")
    sid = new_session(alice)
    a = pending_approval(alice, sid)
    n = len(events(alice, sid))
    r = server.client("dave", "director").post(
        f"/api/approvals/{a['id']}/decision", json={"granted": False, "note": "no"}
    )
    assert r.json()["state"] == "rejected"
    wait_for(lambda: "done" in types(alice, sid)[n:])
    # the runtime explains the rejection (outbox delivery) but never plans or calls the model
    assert [e["type"] for e in events(alice, sid)[n:]] == [
        "approval_decided",
        "user_prompt",
        "text",
        "done",
    ]
    assert events(alice, sid)[-1]["data"]["model_run"] is False


def test_grant_is_session_scoped(server: Server):
    alice = server.client("alice")
    dave = server.client("dave", "director")
    s1, s2 = new_session(alice), new_session(alice)
    a1 = pending_approval(alice, s1)
    dave.post(f"/api/approvals/{a1['id']}/decision", json={"granted": True})
    wait_for(lambda: "skill_loaded" in types(alice, s1))
    a2 = pending_approval(alice, s2)  # same skill+gate, other session: asks again
    assert a2["id"] != a1["id"] and a2["state"] == "requested"
    assert "skill_loaded" not in types(alice, s2)


def test_caller_supplied_session_id(server: Server):
    alice, bob = server.client("alice"), server.client("bob")
    r = alice.post("/api/sessions", json={"id": "plat-123.abc", "title": "t"})
    assert r.status_code == 200 and r.json()["id"] == "plat-123.abc"
    again = alice.post("/api/sessions", json={"id": "plat-123.abc"})  # idempotent for the owner
    assert again.status_code == 200 and again.json()["id"] == "plat-123.abc"
    assert bob.post("/api/sessions", json={"id": "plat-123.abc"}).status_code == 409
    for bad in ["has space", "../x", "x" * 129, "-lead"]:
        assert alice.post("/api/sessions", json={"id": bad}).status_code == 422, bad
    say(alice, "plat-123.abc", "hello")
    wait_for(lambda: "done" in types(alice, "plat-123.abc"))


def test_message_forwards_bearer_as_user_token(server: Server):
    c = server.client("alice")
    c.headers["Authorization"] = "Bearer tok-123"
    sid = new_session(c)
    say(c, sid, "hello")
    wait_for(lambda: "done" in types(c, sid))
    assert server.adapter.seen[-1]["user_token"] == "tok-123"
