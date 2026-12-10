from __future__ import annotations

import time
from pathlib import Path

from hollow.adapters.claude_sdk import ClaudeSDKAdapter
from hollow.adapters.claude_sdk.transcripts import ClaudeTranscriptBridge
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import Plan, Principal, RequestContext
from hollow.store import open_stores

KEY = {"project_key": "proj", "session_id": "sdk-1"}


async def test_bridge_round_trip_scopes_by_session_and_dedupes():
    stores = await open_stores(None)
    a, b = (ClaudeTranscriptBridge(stores.transcripts, s) for s in ("hs-a", "hs-b"))
    assert await a.load(KEY) is None
    await a.append(KEY, [{"type": "user", "uuid": "1"}, {"type": "assistant", "uuid": "2"}])
    await a.append(KEY, [{"type": "assistant", "uuid": "2"}, {"type": "title"}])  # retry overlap
    await a.append({**KEY, "subpath": "subagents/x"}, [{"type": "user", "uuid": "9"}])
    got = await a.load(KEY)
    assert [e["uuid"] if "uuid" in e else e["type"] for e in got] == ["1", "2", "title"]
    assert await b.load(KEY) is None  # other hollow session: isolated
    assert len(await a.load({**KEY, "subpath": "subagents/x"})) == 1
    await stores.aclose()


def adapter(**kw):
    return ClaudeSDKAdapter(GateEngine(GateRegistry()), cli_path="/nonexistent", **kw)


def plan_for(sid: str, harness=None):
    ctx = RequestContext(sid, "r", Principal("u"), "p", extra={"harness": harness or {}})
    return Plan(ctx, False, (), (), {}, None, ())


async def test_session_store_option_and_resume_id_come_from_stores(tmp_path: Path):
    stores = await open_stores(None)
    ad = adapter(idle_ttl_s=10)
    ad.bind_stores(stores)
    assert not ad.has_session("s1")
    st = ad._state(plan_for("s1", {"claude_sdk_session": "sdk-9"}), tmp_path)
    assert ad.has_session("s1") and st.sdk_session_id == "sdk-9"
    opts = ad.build_options(st, plan_for("s1"), ad._hooks(st))
    assert opts.resume == "sdk-9"
    assert isinstance(opts.session_store, ClaudeTranscriptBridge)
    assert opts.env["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] == "1"
    await stores.aclose()


async def test_sdk_env_override_merges(tmp_path: Path):
    ad = adapter(sdk_options={"env": {"CLAUDE_CONFIG_DIR": "/x"}})
    st = ad._state(plan_for("s1"), tmp_path)
    env = ad.build_options(st, plan_for("s1"), ad._hooks(st)).env
    assert env["CLAUDE_CONFIG_DIR"] == "/x" and env["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] == "1"


async def test_persist_mapping_once(tmp_path: Path):
    stores = await open_stores(None)
    from hollow.core.types import SessionRecord

    await stores.sessions.create(SessionRecord("s1", Principal("u"), "t", time.time()))
    ad = adapter()
    ad.bind_stores(stores)
    st = ad._state(plan_for("s1"), tmp_path)
    st.sdk_session_id = "sdk-1"
    await ad._persist_mapping(st)
    assert (await stores.sessions.get("s1")).harness["claude_sdk_session"] == "sdk-1"
    await stores.aclose()


async def test_idle_eviction_keeps_resume_id_and_skips_busy(tmp_path: Path):
    ad = adapter(idle_ttl_s=100)
    idle = ad._state(plan_for("idle"), tmp_path)
    idle.sdk_session_id = "sdk-idle"
    busy = ad._state(plan_for("busy"), tmp_path)
    await busy.lock.acquire()
    fresh = ad._state(plan_for("fresh"), tmp_path)
    idle.last_used = busy.last_used = time.monotonic() - 1000
    fresh.last_used = time.monotonic()
    assert await ad.evict_idle() == ["idle"]
    assert not ad.has_session("idle") and ad.has_session("busy") and ad.has_session("fresh")
    assert ad.sdk_session_id("idle") == "sdk-idle"  # still resumable after eviction
    busy.lock.release()
