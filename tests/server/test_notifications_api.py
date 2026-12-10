"""Durable notifications over HTTP (docs/wave4.md section 1): recipient isolation, read vs delete,
resolution when the approval is decided, and the SSE stream (backlog, live push, Last-Event-ID)."""

from __future__ import annotations

import json
import threading
import time

import httpx

from .conftest import Server, wait_for
from .test_approvals_v2 import MARKER, decide, open_request


def snooze(c, aid, seconds=0.2):
    r = c.post(f"/api/approvals/{aid}/reminder", json={"remind_at": time.time() + seconds})
    assert r.status_code == 200, r.text


def delivered(c, n=1):
    wait_for(lambda: len(c.get("/api/notifications").json()) >= n, timeout=6)
    return c.get("/api/notifications").json()


def sse_events(c, headers=None, limit=1, timeout=8.0):
    """Collect up to `limit` notification frames from the stream (then stop)."""
    got: list[tuple[str, dict]] = []
    end = time.time() + timeout
    try:
        with c.stream(
            "GET", "/api/notifications/stream", headers=headers or {}, timeout=timeout
        ) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            cur_id = ""
            for line in r.iter_lines():
                if line.startswith("id: "):
                    cur_id = line[4:]
                elif line.startswith("data: "):
                    got.append((cur_id, json.loads(line[6:])))
                    if len(got) >= limit:
                        break
                if time.time() > end:
                    break
    except httpx.ReadTimeout:
        pass  # no (more) frames within the window
    return got


def test_notifications_are_private_and_read_not_deleted(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    bob = server.client("bob", "release-manager")
    _, a = open_request(alice)
    snooze(dave, a["id"])
    (n,) = delivered(dave)
    assert n["type"] == "reminder" and n["approval_id"] == a["id"] and n["read_at"] is None
    assert MARKER not in json.dumps(n)
    # bob and alice see nothing, and cannot read or mark dave's notification
    for other in (alice, bob):
        assert other.get("/api/notifications").json() == []
        assert other.post("/api/notifications/read", json={"ids": [n["id"]]}).json() == {"read": 0}
        assert other.post("/api/notifications/read", json={}).json() == {"read": 0}
    assert dave.get("/api/notifications?unread=1").json()[0]["id"] == n["id"]  # untouched
    # anonymous callers are rejected everywhere
    anon = server.client()
    assert anon.get("/api/notifications").status_code == 401
    assert anon.post("/api/notifications/read", json={}).status_code == 401
    assert anon.get("/api/notifications/stream").status_code == 401
    # dave marks his own read: kept, no longer unread
    assert dave.post("/api/notifications/read", json={"ids": [n["id"]]}).json() == {"read": 1}
    assert dave.get("/api/notifications?unread=1").json() == []
    kept = dave.get("/api/notifications").json()
    assert [x["id"] for x in kept] == [n["id"]] and kept[0]["read_at"] is not None
    assert dave.delete("/api/notifications").json() == {"cleared": 0}  # nothing left unread


def test_deciding_the_approval_resolves_its_notifications(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    _, a = open_request(alice)
    snooze(dave, a["id"])
    delivered(dave)
    assert decide(dave, a["id"]).status_code == 200
    assert dave.get("/api/notifications").json() == []  # resolved: hidden by default
    assert dave.get("/api/notifications?unread=1").json() == []


def test_stream_replays_unread_backlog_then_pushes_live(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    bob = server.client("bob", "release-manager")
    _, a1 = open_request(alice, "one")
    _, a2 = open_request(alice, "two")
    snooze(dave, a1["id"])
    (n1,) = delivered(dave)
    # backlog on connect
    ((eid, first),) = sse_events(dave)
    assert eid == n1["id"] == first["id"] and first["approval_id"] == a1["id"]
    # Last-Event-ID: nothing newer yet, so a live push is the next (and only) frame
    threading.Timer(0.3, lambda: snooze(dave, a2["id"], 0.2)).start()
    ((eid2, second),) = sse_events(dave, headers={"Last-Event-ID": n1["id"]})
    assert second["approval_id"] == a2["id"] and eid2 == second["id"] != n1["id"]
    # bob's stream never carries dave's notifications
    assert sse_events(bob, timeout=1.0, limit=1) == []
    # read ones are not replayed
    dave.post("/api/notifications/read", json={})
    assert sse_events(dave, timeout=1.0, limit=1) == []


def test_stream_pushes_resolution_when_approval_is_decided(server: Server):
    alice, dave = server.client("alice"), server.client("dave", "director")
    _, a = open_request(alice, "resolve-me")
    snooze(dave, a["id"])
    (n,) = delivered(dave)

    def decide():
        r = dave.post(f"/api/approvals/{a['id']}/decision", json={"granted": False})
        assert r.status_code == 200, r.text

    threading.Timer(0.5, decide).start()
    frames = sse_events(dave, limit=2)
    assert [f["id"] for _, f in frames] == [n["id"], n["id"]]
    assert frames[0][1]["resolved_at"] is None and frames[1][1]["resolved_at"] is not None
