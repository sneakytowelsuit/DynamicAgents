"""Audit API, mounted in a minimal app (app.py wires it with two lines)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from hollow.core.types import AuditRecord, IdentityMode, Principal, RoleHierarchy, SessionRecord
from hollow.host.problem_http import install_problem_handlers
from hollow.server.audit import audit_router
from hollow.server.auth import Authenticator, AuthSettings
from hollow.store import Stores, open_stores

H = RoleHierarchy()
PJ = "application/problem+json"


def rec(i: int, session: str, requester: str, **kw) -> AuditRecord:
    return AuditRecord(
        id=f"a{i}", ts=100.0 + i, session_id=session, request_id=f"r{i}", server="tickets",
        tool="create_ticket", skill="ticket-desk", requester=requester, acting_as=requester,
        actor="hollow-agent", identity_mode=IdentityMode.AGENT_FOR_USER,
        approval_ids=("ap1",), approvers=("bob",), **kw,
    )  # fmt: skip


@pytest.fixture
def api() -> Iterator[TestClient]:
    async def seed() -> Stores:
        stores = await open_stores(None)
        for sid, who in [("s-alice", "alice"), ("s-bob", "bob")]:
            await stores.sessions.create(
                SessionRecord(id=sid, owner=Principal(subject=who), title="t", created_at=1.0)
            )
        await stores.audit.append(rec(1, "s-alice", "alice"))
        await stores.audit.append(rec(2, "s-bob", "bob", outcome="denied", problem={"status": 403}))
        await stores.audit.append(rec(3, "s-alice", "alice"))
        return stores

    stores = asyncio.run(seed())
    auth = Authenticator(AuthSettings(mode="dev", allow_dev=True), H)
    app = FastAPI()
    install_problem_handlers(app)

    async def me(request: Request) -> Principal:
        return await auth.authenticate(request)

    app.include_router(audit_router(lambda: stores, me, H))
    with TestClient(app) as c:
        yield c


def hdr(user: str, roles: str = "") -> dict[str, str]:
    return {"X-Dev-User": f"{user};{roles}"}


def test_owner_reads_session_audit(api: TestClient) -> None:
    r = api.get("/api/sessions/s-alice/audit", headers=hdr("alice"))
    assert r.status_code == 200
    rows = r.json()
    assert [x["id"] for x in rows] == ["a1", "a3"]
    assert rows[0]["identity_mode"] == "agent_for_user" and rows[0]["approval_ids"] == ["ap1"]
    assert (
        api.get("/api/sessions/s-alice/audit?since=102", headers=hdr("alice")).json()[0]["id"]
        == "a3"
    )
    assert len(api.get("/api/sessions/s-alice/audit?limit=1", headers=hdr("alice")).json()) == 1


def test_other_user_and_unknown_session_get_404_problem(api: TestClient) -> None:
    for sid, user in [("s-alice", "bob"), ("nope", "alice"), ("s-alice", "root")]:
        r = api.get(f"/api/sessions/{sid}/audit", headers=hdr(user, "admin"))
        assert r.status_code == 404  # even admins: ownership, not level
        assert r.headers["content-type"].startswith(PJ)
        assert r.json()["type"].endswith("not-found")


def test_unauthenticated_is_401_problem(api: TestClient) -> None:
    r = api.get("/api/sessions/s-alice/audit")
    assert r.status_code == 401 and r.headers["content-type"].startswith(PJ)
    assert api.get("/api/audit").status_code == 401


def test_admin_audit_requires_admin_level(api: TestClient) -> None:
    r = api.get("/api/audit", headers=hdr("mgr", "manager"))
    assert r.status_code == 403 and r.headers["content-type"].startswith(PJ)
    assert r.json()["type"].endswith("forbidden")
    assert r.json()["required"]["min_level"] == "admin"
    assert api.get("/api/audit", headers=hdr("alice")).status_code == 403


def test_admin_audit_filters(api: TestClient) -> None:
    a = hdr("root", "admin")
    assert [x["id"] for x in api.get("/api/audit", headers=a).json()] == ["a1", "a2", "a3"]
    assert [x["id"] for x in api.get("/api/audit?requester=bob", headers=a).json()] == ["a2"]
    assert [x["id"] for x in api.get("/api/audit?session_id=s-alice", headers=a).json()] == [
        "a1",
        "a3",
    ]
    assert [x["id"] for x in api.get("/api/audit?since=102.5", headers=a).json()] == ["a3"]
    assert [x["id"] for x in api.get("/api/audit?limit=2", headers=a).json()] == ["a2", "a3"]
    bad = api.get("/api/audit?limit=0", headers=a)
    assert bad.status_code == 422 and bad.headers["content-type"].startswith(PJ)
    assert api.get("/api/audit", headers=a).json()[1]["problem"] == {"status": 403}


def test_audit_routes_are_mounted_on_the_real_app():
    """Regression: the router existed but create_app never included it (404 in the E2E).
    FastAPI keeps included routers as one opaque entry, so probe with a real request:
    without credentials the route must answer 401, not 404."""
    from fastapi.testclient import TestClient

    from hollow.server.app import create_app

    client = TestClient(create_app())
    for path in ("/api/audit", "/api/sessions/s1/audit"):
        r = client.get(path)
        assert r.status_code == 401, (path, r.status_code, r.text)
