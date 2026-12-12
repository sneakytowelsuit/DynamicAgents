"""Skill update reviews over HTTP: they show up in the approver inbox, only reviewers may decide,
and deciding resumes no session (docs/wave4.md section 2)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn

from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy
from hollow.host import AgentHost
from hollow.server.app import create_app
from hollow.store import Stores, open_stores

from .rig import TEXT_STATS_V2_SCRIPT, Remote, make_source, serve


async def _open() -> Stores:
    return await open_stores(None)


class _Idle:
    name = "idle"
    profile = CLAUDE_PROFILE

    def __init__(self) -> None:
        self.turns = 0

    def factory(self, plan):  # type: ignore[no-untyped-def]
        return self

    async def run(self, plan, workspace):  # type: ignore[no-untyped-def]
        self.turns += 1
        return
        yield


@dataclass
class Live:
    url: str
    stores: Stores
    remote: Remote
    adapter: _Idle
    now: list[float]

    def tick(self) -> None:
        """Let the source's refresh interval pass (the next /api/skills re-reads the remote)."""
        self.now[0] += 10_000

    def client(self, user: str, roles: str = "") -> httpx.Client:
        return httpx.Client(
            base_url=self.url, headers={"X-Dev-User": f"{user};{roles}"}, timeout=10
        )


def boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviewers: ApproverPolicy | None):
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("HOLLOW_ALLOW_DEV_AUTH", "1")
    with serve(tmp_path) as remote:
        stores = asyncio.run(_open())
        cfg = HollowConfig(workspace_root=tmp_path / "ws")
        engine = GateEngine(GateRegistry(), stores.approvals, standing=stores.standing)
        adapter = _Idle()
        now = [time.time()]
        kw = {"reviewers": reviewers} if reviewers else {}
        source = make_source(remote, stores, clock=lambda: now[0], **kw)
        host = AgentHost(cfg, stores, engine, None, adapter, sources=[source])
        app = create_app(host=host, outbox_poll_s=0.05, sweep_interval_s=0.1)
        srv = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
        )
        t = threading.Thread(target=srv.run, daemon=True)
        t.start()
        end = time.time() + 10
        while not srv.started and time.time() < end:
            time.sleep(0.01)
        assert srv.started
        port = srv.servers[0].sockets[0].getsockname()[1]
        try:
            yield Live(f"http://127.0.0.1:{port}", stores, remote, adapter, now)
        finally:
            srv.should_exit = True
            t.join(timeout=10)


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    yield from boot(tmp_path, monkeypatch, None)


@pytest.fixture
def live_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    pol = ApproverPolicy(roles=frozenset({"skill-reviewer"}), min_level=None)
    yield from boot(tmp_path, monkeypatch, pol)


def skills(c: httpx.Client) -> set[str]:
    r = c.get("/api/skills")
    assert r.status_code == 200, r.text
    return {s["name"] for s in r.json()}


def inbox(c: httpx.Client) -> list[dict]:
    r = c.get("/api/approvals")
    assert r.status_code == 200, r.text
    return r.json()


def test_review_is_in_the_admin_inbox_with_source_skill_digests_and_diff(live: Live) -> None:
    admin, user = live.client("root", "admin"), live.client("alice")
    assert skills(user) == {"style-guide"}  # text-stats is held
    (card,) = inbox(admin)
    assert card["kind"] == "skill_update" and card["source"] == "mcp:skills"
    assert card["skill"] == "text-stats" and card["gate"] == "skill-update"
    assert card["skill_digest"] and card["can_decide"] is True
    assert "adds script scripts/word_stats.py" in card["summary"]
    assert card["session_id"] == "skill-source:mcp:skills"
    assert inbox(user) == []  # not a reviewer: it is not in their inbox
    assert inbox(live.client("mgr", "manager")) == []  # admin only by default


def test_only_reviewers_decide_and_grant_makes_the_version_the_baseline(live: Live) -> None:
    admin, mgr = live.client("root", "admin"), live.client("mgr", "manager")
    skills(admin)
    (card,) = inbox(admin)
    r = mgr.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    assert r.status_code == 403
    assert skills(admin) == {"style-guide"}
    r = admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    assert r.status_code == 200 and r.json()["state"] == "granted"
    assert skills(admin) == {"style-guide", "text-stats"}
    # decided once: a second decision conflicts
    again = admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": False})
    assert again.status_code == 409


def test_deciding_a_review_resumes_nothing(live: Live) -> None:
    admin = live.client("root", "admin")
    skills(admin)
    (card,) = inbox(admin)
    admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    time.sleep(0.4)  # let the outbox worker poll a few times
    assert live.adapter.turns == 0
    sid = card["session_id"]

    async def check() -> None:
        assert await live.stores.outbox.claim("resume", 10, 60.0) == []
        assert list(await live.stores.events.since(sid, 0)) == []
        assert await live.stores.sessions.get(sid) is None

    asyncio.run(check())


def test_rejection_is_final_and_a_review_cannot_be_scheduled_or_re_requested(live: Live) -> None:
    admin = live.client("root", "admin")
    skills(admin)
    (card,) = inbox(admin)
    aid = card["id"]
    r = admin.post(
        f"/api/approvals/{aid}/decision",
        json={"granted": True, "effective_at": "2099-01-01T00:00:00Z"},
    )
    assert r.status_code == 422  # not a session grant: no schedule, no validity window
    r = admin.post(f"/api/approvals/{aid}/decision", json={"granted": False, "note": "no scripts"})
    assert r.status_code == 200 and r.json()["state"] == "rejected"
    live.tick()
    assert skills(admin) == {"style-guide"}  # the same rejected content is not offered again
    assert inbox(admin) == []
    # the requester is the source itself: nobody can "request again"
    assert admin.post(f"/api/approvals/{aid}/rerequest", json={}).status_code in (403, 404, 409)


def test_a_new_script_version_while_reviewing_keeps_the_old_one_serving(live: Live) -> None:
    admin = live.client("root", "admin")
    skills(admin)
    (card,) = inbox(admin)
    admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    base = card["skill_digest"]
    live.remote.write("text-stats/scripts/word_stats.py", TEXT_STATS_V2_SCRIPT)
    live.tick()
    assert "text-stats" in skills(admin)
    (v2,) = inbox(admin)
    assert v2["from_digest"] == base and v2["skill_digest"] != base
    assert "script scripts/word_stats.py changed" in v2["summary"]


def test_per_source_reviewer_role_replaces_admin(live_role: Live) -> None:
    live = live_role
    admin, rev = live.client("root", "admin"), live.client("carol", "skill-reviewer")
    skills(admin)
    assert inbox(admin) == []  # configured reviewers only: admin is not one unless listed
    (card,) = inbox(rev)
    assert card["can_decide"]
    assert (
        admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": True}).status_code
        == 403
    )
    assert (
        rev.post(f"/api/approvals/{card['id']}/decision", json={"granted": True}).status_code == 200
    )
    assert "text-stats" in skills(rev)


# ---------------------------------------------------------------- reviewer notifications


def notes(c: httpx.Client, unread: bool = False) -> list[dict]:
    r = c.get("/api/notifications" + ("?unread=1" if unread else ""))
    assert r.status_code == 200, r.text
    return r.json()


def test_admins_are_notified_of_a_held_update_per_viewer_and_it_resolves(live: Live) -> None:
    alice, dave = live.client("alice", "admin"), live.client("dave", "admin")
    bob, mgr = live.client("bob"), live.client("mgr", "manager")
    skills(alice)  # first refresh holds text-stats and opens the review
    (card,) = inbox(alice)
    (na,) = notes(alice)
    assert na["type"] == "skill_update" and na["approval_id"] == card["id"]
    assert na["data"]["source"] == "mcp:skills" and na["data"]["skill"] == "text-stats"
    assert "adds script scripts/word_stats.py" in na["data"]["summary"]
    assert na["data"]["to_digest"] == card["skill_digest"][:12]
    assert na["data"]["from_digest"] is None
    assert [n["id"] for n in notes(dave)] == [na["id"]]  # every admin
    assert notes(bob) == [] and notes(mgr) == []  # isolation: not a reviewer
    # polling again never duplicates (dedupe key review:<approval>:role:admin)
    live.tick()
    skills(alice)
    assert len(notes(alice)) == 1
    # read is per viewer
    assert alice.post("/api/notifications/read", json={"ids": [na["id"]]}).json() == {"read": 1}
    assert notes(alice, unread=True) == [] and len(notes(dave, unread=True)) == 1
    assert bob.post("/api/notifications/read", json={"ids": [na["id"]]}).json() == {"read": 0}
    # deciding resolves it for all admins
    r = dave.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    assert r.status_code == 200
    assert notes(alice) == [] and notes(dave) == []


def test_review_notification_goes_to_the_configured_reviewer_role_only(live_role: Live) -> None:
    admin, rev = live_role.client("root", "admin"), live_role.client("carol", "skill-reviewer")
    skills(admin)
    assert notes(admin) == []
    (n,) = notes(rev)
    assert n["type"] == "skill_update"


def test_admin_stream_receives_the_review_notification(live: Live) -> None:
    admin, bob = live.client("root", "admin"), live.client("bob")
    threading.Timer(0.3, lambda: skills(admin)).start()
    frames = []
    with admin.stream("GET", "/api/notifications/stream", timeout=8.0) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("data: "):
                frames.append(json.loads(line[6:]))
                break
    assert frames[0]["type"] == "skill_update" and frames[0]["data"]["skill"] == "text-stats"
    assert notes(bob) == []


def test_decided_reviews_stay_in_the_reviewers_history(live: Live) -> None:
    admin, user = live.client("root", "admin"), live.client("alice")
    mgr = live.client("m", "manager")
    skills(admin)
    (card,) = inbox(admin)
    admin.post(f"/api/approvals/{card['id']}/decision", json={"granted": True})
    assert inbox(admin) == []  # no longer pending
    for state in ("granted", "all"):
        (done,) = admin.get(f"/api/approvals?state={state}").json()
        assert done["id"] == card["id"] and done["state"] == "granted"
    assert admin.get("/api/approvals?state=rejected").json() == []
    for other in (user, mgr):  # only eligible reviewers see the history
        assert other.get("/api/approvals?state=granted").json() == []
