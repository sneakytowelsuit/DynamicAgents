"""Every 4xx/5xx is application/problem+json (RFC 9457)."""

from __future__ import annotations

import pytest

from .conftest import Server, wait_for
from .test_api import new_session, say

PJ = "application/problem+json"


def assert_problem(r, status, slug, **members):
    assert r.status_code == status, r.text
    assert r.headers["content-type"].split(";")[0] == PJ
    b = r.json()
    assert b["status"] == status and b["title"] and b["type"].endswith(slug)
    assert b["instance"].startswith("urn:uuid:")
    for k, v in members.items():
        assert b[k] == v, (k, b)
    return b


def test_unauthorized_keeps_www_authenticate_when_set(server: Server):
    b = assert_problem(server.client().get("/api/me"), 401, "unauthorized")
    assert "missing" in b["detail"]


def test_not_found_and_unknown_route(server: Server):
    c = server.client("alice")
    assert_problem(c.get("/api/sessions/nope"), 404, "not-found", detail="session not found")
    assert_problem(c.get("/api/nothing-here"), 404, "not-found")
    assert_problem(c.post("/api/approvals/zzz/decision", json={"granted": True}), 404, "not-found")
    r = c.put("/api/me")
    assert r.status_code == 405 and r.headers["content-type"].startswith(PJ)
    assert r.json()["type"] == "about:blank" and r.json()["title"] == "Method Not Allowed"


def test_validation_422(server: Server):
    c = server.client("alice")
    sid = new_session(c)
    b = assert_problem(
        c.post(f"/api/sessions/{sid}/messages", json={"prompt": ""}), 422, "validation-error"
    )
    assert b["errors"][0]["loc"] == "body.prompt" and b["errors"][0]["msg"]
    b = assert_problem(c.post("/api/sessions", json={"id": "has space"}), 422, "validation-error")
    assert b["errors"][0]["loc"] == "body.id"


def test_conflicts_and_busy(server: Server):
    alice, bob = server.client("alice"), server.client("bob")
    assert alice.post("/api/sessions", json={"id": "plat-1"}).status_code == 200
    assert_problem(bob.post("/api/sessions", json={"id": "plat-1"}), 409, "conflict")
    sid = new_session(alice)
    say(alice, sid, "slow please")
    r = alice.post(f"/api/sessions/{sid}/messages", json={"prompt": "again"})
    b = assert_problem(r, 409, "session-busy", retryable=True)
    assert r.headers["retry-after"] == str(b["retry_after_s"])
    server.adapter.release.set()
    wait_for(
        lambda: "done" in [e["type"] for e in alice.get(f"/api/sessions/{sid}").json()["events"]]
    )


def test_approval_forbidden_and_already_decided(server: Server):
    alice = server.client("alice")
    sid = new_session(alice)
    say(alice, sid, "please deploy")
    wait_for(lambda: bool(alice.get("/api/approvals").json()))
    aid = alice.get("/api/approvals").json()[0]["id"]
    alice.patch(f"/api/approvals/{aid}/summary", json={"share": True})
    r = alice.post(f"/api/approvals/{aid}/decision", json={"granted": True})
    b = assert_problem(r, 403, "forbidden", approval_id=aid)
    assert "self-approval" in b["detail"] and "roles" in b["approvers"]
    dave = server.client("dave", "director")
    assert dave.post(f"/api/approvals/{aid}/decision", json={"granted": True}).status_code == 200
    b = assert_problem(
        dave.post(f"/api/approvals/{aid}/decision", json={"granted": True}), 409, "conflict"
    )
    assert b["approval_id"] == aid


def test_problem_docs_unauthenticated(server: Server):
    anon = server.client()
    r = anon.get("/api/problems/gate-denied")
    assert r.status_code == 200
    d = r.json()
    assert d["title"] == "Denied by a gate" and d["status"] == 403
    assert [g["name"] for g in d["gates"]] == ["release_ok"]
    assert "gates" not in anon.get("/api/problems/not-found").json()
    assert_problem(anon.get("/api/problems/bogus"), 404, "not-found")


def test_generic_500_hides_internals_and_logs_instance(caplog):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hollow.host.problem_http import install_problem_handlers

    app = FastAPI()
    install_problem_handlers(app)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("secret-internal-detail")

    with caplog.at_level("ERROR"):
        r = TestClient(app, raise_server_exceptions=False).get("/boom")
    b = assert_problem(r, 500, "internal-error")
    assert "secret" not in r.text
    assert any(b["instance"] in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("status", [400, 403, 418, 503])
def test_plain_http_exception_mapping(status):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from hollow.host.problem_http import install_problem_handlers

    app = FastAPI()
    install_problem_handlers(app)

    @app.get("/x")
    async def x():
        raise HTTPException(status, "why", headers={"WWW-Authenticate": "Bearer"})

    r = TestClient(app).get("/x")
    assert r.status_code == status and r.headers["content-type"].startswith(PJ)
    assert r.json()["detail"] == "why" and r.headers["www-authenticate"] == "Bearer"
