"""Test rig: the demo SEP-2640 skills server on a free port (real uvicorn thread, real HTTP)
and McpSkillSources pointed at it."""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn

from hollow.core.types import ApproverPolicy, IdentityMode, McpServerSpec
from hollow.identity.broker import StaticCredentialBroker
from hollow.sources.mcp import McpSkillSource
from hollow_demo.skills_server.server import create_app

DEMO_SKILLS = Path(__file__).resolve().parents[2] / "demo" / "remote-skills"


@dataclass
class Remote:
    url: str  # .../mcp
    root: Path  # the directory it serves; editing files here publishes a new version

    def write(self, rel: str, text: str | bytes) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text()

    def remove(self, rel: str) -> None:
        shutil.rmtree(self.root / rel) if (self.root / rel).is_dir() else (self.root / rel).unlink()

    def spec(self, name: str = "skills") -> McpServerSpec:
        return McpServerSpec(name, self.url, IdentityMode.AGENT, audience="skills-mcp")


@contextmanager
def serve(tmp_path: Path, *, advertise: bool = True, copy_demo: bool = True) -> Iterator[Remote]:
    root = tmp_path / "remote-skills"
    if copy_demo:
        shutil.copytree(DEMO_SKILLS, root)
    else:
        root.mkdir()
    app = create_app(root, auth="none", advertise=advertise)
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not srv.started and time.time() < deadline:
        time.sleep(0.01)
    assert srv.started, "demo skills server did not start"
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield Remote(f"http://127.0.0.1:{port}/mcp", root)
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def make_source(remote: Remote, stores: Any, **kw: Any) -> McpSkillSource:
    kw.setdefault("name", "mcp:skills")
    # Most of the suite exercises the opt-in `guarded` matrix; strict (the default) has
    # tests/mcp_skills/test_strict.py.
    kw.setdefault("trust", "guarded")
    return McpSkillSource(
        server=remote.spec(),
        versions=stores.skill_versions,
        approvals=stores.approvals,
        broker=kw.pop("broker", StaticCredentialBroker()),
        audit=stores.audit,
        notifications=kw.pop("notifications", stores.notifications),
        **kw,
    )


ADMIN = ApproverPolicy(min_level="admin")

TEXT_STATS_V2_SCRIPT = '"""Changed."""\nprint("v2")\n'
