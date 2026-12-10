# ruff: noqa: E501
"""Live check of a cold session resume (haiku; spends a little subscription).

Process A: a turn that states a secret word. Then every in-process object is dropped (new adapter,
new host) and the CLAUDE_CONFIG_DIR is a different empty temp dir, so the CLI's local transcript is
truly gone; only the stores survive. Process B: same session id, asks for the word.
Run: direnv exec . uv run python scripts/cold_resume.py
"""

import asyncio
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from hollow.adapters.claude_sdk import ClaudeSDKAdapter
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import InvokeKind, InvokeRequest, Principal
from hollow.host import AgentHost
from hollow.store import Stores, open_stores

CREDS = Path.home() / ".claude" / ".credentials.json"
WORD = "tangerine-" + uuid.uuid4().hex[:5]


def fresh_config_dir() -> str:
    d = Path(tempfile.mkdtemp(prefix="hollow-cfg-"))
    if CREDS.exists():
        shutil.copy(CREDS, d / ".credentials.json")
    return str(d)


def make_host(stores: Stores, ws: Path, cfg_dir: str) -> tuple[AgentHost, ClaudeSDKAdapter]:
    config = HollowConfig(workspace_root=ws)
    engine = GateEngine(GateRegistry(), stores.approvals)
    adapter = ClaudeSDKAdapter.from_config(
        config,
        engine,
        model="claude-haiku-5-5",
        max_turns=3,
        sdk_options={"env": {"CLAUDE_CONFIG_DIR": cfg_dir}},
    )
    return AgentHost(config, stores, engine, None, adapter, sources=[]), adapter


async def turn(host: AgentHost, sid: str, prompt: str) -> str:
    text = []
    req = InvokeRequest(
        InvokeKind.MESSAGE, sid, uuid.uuid4().hex[:8], Principal("cold"), prompt=prompt
    )
    async for e in host.invoke_stream(req):
        if e.type == "text":
            text.append(e.data["text"])
        if e.type == "error":
            print("ERROR", e.data)
    return " ".join(text)


async def main() -> None:
    os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] = "1"
    stores = await open_stores(None)
    ws = Path(tempfile.mkdtemp(prefix="hollow-cold-ws-"))
    sid = "cold-" + uuid.uuid4().hex[:6]
    cfg_a, cfg_b = fresh_config_dir(), fresh_config_dir()
    try:
        host_a, adapter_a = make_host(stores, ws, cfg_a)
        print("A:", await turn(host_a, sid, f"Remember this secret word: {WORD}. Reply only 'ok'."))
        await host_a.aclose()
        del host_a, adapter_a
        rec = await stores.sessions.get(sid)
        print("stored mapping:", dict(rec.harness) if rec else None)
        host_b, adapter_b = make_host(stores, ws, cfg_b)
        assert not adapter_b.has_session(sid), "must be cold"
        reply = await turn(
            host_b, sid, "What was the secret word I told you? Reply with just the word."
        )
        print("B:", reply)
        print("RESULT:", "PASS" if WORD in reply else "FAIL", f"(expected {WORD})")
        await host_b.aclose()
    finally:
        for d in (cfg_a, cfg_b):
            shutil.rmtree(d, ignore_errors=True)


asyncio.run(main())
