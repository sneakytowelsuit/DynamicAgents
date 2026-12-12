from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from store.conftest import pg_dsn  # noqa: F401  (throwaway-Postgres fixture)

from hollow.adapters.claude_sdk.adapter import default_ledger as SessionLedger
from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, HollowEvent, Plan, Stage
from hollow.host import AgentHost
from hollow.sources import LocalSkillSource
from hollow.store import Stores, open_stores

SKILL = """---
name: {name}
description: A skill.
allowed-tools: Bash(echo:*)
metadata:
  hollow-requires: "{gate}"
---
{body}
"""


class FakeHarness:
    """Scripted adapter. 'load NAME' tries the LOAD gates through the real engine; 'tools?' reports
    whether Bash(echo hi) is permitted by this session's ledger; 'slow' blocks on `release`."""

    name = "fake"
    profile = CLAUDE_PROFILE

    def __init__(self, engine: GateEngine):
        self.engine = engine
        self.ledgers: dict[str, SessionLedger] = {}
        self.release = asyncio.Event()
        self.runs: list[dict] = []  # per run: prompt, principal, extra

    def factory(self, plan: Plan) -> FakeHarness:
        return self

    def has_session(self, sid: str) -> bool:
        return sid in self.ledgers

    async def run(self, plan: Plan, workspace: Path):
        req = plan.request
        self.runs.append(
            {
                "prompt": req.prompt,
                "principal": req.principal.subject,
                "extra": dict(req.extra),
                "notes": plan.context_notes,
            }
        )
        led = self.ledgers.setdefault(req.session_id, SessionLedger(["Read"]))
        visible = {m.name: m for m in plan.visible_skills}
        for n in req.extra.get("rehydrated_skills", ()):
            led.unlock(visible[n])

        def ev(t: str, **d: object) -> HollowEvent:
            return HollowEvent(t, req.session_id, req.request_id, d)  # type: ignore[arg-type]

        if "slow" in req.prompt:
            await self.release.wait()
        if req.prompt.startswith("load "):
            m = visible[req.prompt.split()[1]]
            d = await self.engine.evaluate(Stage.LOAD, req, m)
            if d.allowed:
                led.unlock(m)
                yield ev("skill_loaded", skill=m.name)
            else:
                for o in d.outcomes:
                    if o.result.approval_id:
                        yield ev(
                            "approval_requested",
                            approval_id=o.result.approval_id,
                            skill=m.name,
                            gate=o.gate,
                            reason=o.result.reason,
                        )
        if "tools?" in req.prompt:
            yield ev("text", text=f"echo permitted={led.permits('Bash', {'command': 'echo hi'})}")
        yield ev("done")


class Env:
    def __init__(self, tmp: Path, stores: Stores):
        self.tmp = tmp
        self.skills = tmp / "skills"
        self.skills.mkdir()
        self.flag = {"open": True}
        self.registry = GateRegistry()
        self.registry.gate("flag", message="flag closed")(lambda ctx: self.flag["open"])
        self.registry.gate(
            "needs_ok",
            on_deny="ask",
            message="needs sign-off",
            approvers=ApproverPolicy(min_level="director"),
        )(lambda ctx: False)
        self.stores = stores
        self.config = HollowConfig(workspace_root=tmp / "ws")

    def write_skill(self, name: str, gate: str, body: str = "body") -> None:
        d = self.skills / name
        d.mkdir(exist_ok=True)
        (d / "SKILL.md").write_text(SKILL.format(name=name, gate=gate, body=body))

    def host(self, **kw) -> tuple[AgentHost, FakeHarness]:
        """A fresh 'process': new engine, adapter and host over the SAME stores."""
        engine = GateEngine(
            self.registry,
            self.stores.approvals,
            default_approvers=self.config.rbac.default_approvers.to_policy(),
        )
        adapter = FakeHarness(engine)
        host = AgentHost(
            self.config,
            self.stores,
            engine,
            None,
            adapter,
            sources=[LocalSkillSource(self.skills)],
            **kw,
        )
        return host, adapter


async def pending_outbox(stores: Stores) -> list[dict]:
    """Undelivered outbox rows (backend internals; tests only)."""
    pool = getattr(stores.sessions, "_pool", None)
    if pool is not None:
        rows = await pool.fetch("SELECT topic FROM outbox WHERE done_at IS NULL")
        return [{"topic": r["topic"]} for r in rows]
    return [r for r in stores.outbox._rows.values() if not r["done"]]  # type: ignore[attr-defined]


@pytest.fixture(params=["memory", "postgres"])
async def env(request: pytest.FixtureRequest, tmp_path: Path):
    """Every host test runs on both backends (postgres skips without initdb)."""
    if request.param == "memory":
        stores = await open_stores(None)
    else:
        stores = await open_stores(request.getfixturevalue("pg_dsn"))
        pool = stores.sessions._pool  # type: ignore[attr-defined]
        tables = await pool.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            " AND tablename <> 'schema_migrations'"
        )
        await pool.execute(f"TRUNCATE {', '.join(r['tablename'] for r in tables)} RESTART IDENTITY")
    yield Env(tmp_path, stores)
    await stores.aclose()
