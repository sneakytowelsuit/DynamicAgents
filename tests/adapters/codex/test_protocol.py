from __future__ import annotations

import asyncio
import json

import pytest

from hollow.adapters.codex import protocol as proto


class Pipe:
    def __init__(self):
        self.inbox: asyncio.Queue[str | None] = asyncio.Queue()
        self.written: list[dict] = []

    async def readline(self):
        return await self.inbox.get()

    async def write(self, line):
        self.written.append(json.loads(line))

    async def close(self):
        pass

    def feed(self, obj):
        self.inbox.put_nowait(json.dumps(obj))


async def test_requests_match_responses_and_errors():
    pipe, seen = Pipe(), []
    peer = proto.AppServerPeer(pipe, lambda k, p: seen.append((k, p)))
    peer.start()
    t = asyncio.create_task(peer.request("thread/start", {"a": 1}))
    await asyncio.sleep(0)
    assert pipe.written[0] == {"id": 1, "method": "thread/start", "params": {"a": 1}}
    pipe.feed({"id": 1, "result": {"thread": {"id": "x"}}})
    assert await t == {"thread": {"id": "x"}}
    t = asyncio.create_task(peer.request("thread/resume", {}))
    await asyncio.sleep(0)
    pipe.feed({"id": 2, "error": {"code": -1, "message": "no rollout"}})
    with pytest.raises(proto.RpcError, match="thread/resume: no rollout"):
        await t
    assert seen == []
    await peer.close()


async def test_server_messages_reach_the_sink_in_order_and_eof_is_reported():
    pipe, seen = Pipe(), []
    peer = proto.AppServerPeer(pipe, lambda k, p: seen.append((k, p)))
    peer.start()
    pipe.feed({"method": "turn/started", "params": {"threadId": "t"}})
    pipe.feed({"id": "a", "method": "item/commandExecution/requestApproval", "params": {}})
    pipe.inbox.put_nowait("not json")
    pipe.inbox.put_nowait(None)
    await asyncio.sleep(0.05)
    assert [k for k, _ in seen] == ["notification", "request", "eof"]
    assert seen[1][1]["id"] == "a"
    with pytest.raises(ConnectionError):
        await peer.request("x")
    await peer.close()


async def test_a_request_without_an_answer_times_out():
    pipe = Pipe()
    peer = proto.AppServerPeer(pipe, lambda *_: None)
    peer.start()
    with pytest.raises(TimeoutError):
        await peer.request("x", deadline_s=0.05)
    await peer.close()
