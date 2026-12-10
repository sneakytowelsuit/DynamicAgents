# ruff: noqa: E501
"""One real end-to-end run (haiku): runtime + adapter + gates + skills. Spends subscription tokens.

Turn 1 loads the ungated skill; turn 2 asks for weather with network forced off (denied by gate).
"""
import asyncio
import sys
import tempfile
import uuid
from pathlib import Path

from hollow.adapters.claude_sdk import ClaudeSDKAdapter
from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import import_gate_modules, load_config
from hollow.core.gates import GateEngine, default_registry
from hollow.core.runtime import HollowRuntime
from hollow.core.types import Policy, Principal, RequestContext
from hollow.sources import LocalSkillSource

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


async def main() -> None:
    cfg = load_config(ROOT / "hollow.yaml")
    cfg = cfg.model_copy(update={"workspace_root": Path(tempfile.mkdtemp(prefix="hollow-smoke-"))})
    import_gate_modules(cfg)
    approvals = InMemoryApprovalStore()
    engine = GateEngine(
        default_registry, approvals, default_approvers=cfg.rbac.default_approvers.to_policy(),
        base_uri=cfg.problems.base_uri,
    )
    adapter = ClaudeSDKAdapter.from_config(cfg, engine, model="claude-haiku-5-5", max_turns=6)
    rt = HollowRuntime(cfg, [LocalSkillSource(ROOT / "skills")], engine, None, adapter.factory)
    sid = "smoke-" + uuid.uuid4().hex[:6]
    p = Principal("smoke", roles=frozenset())
    prompts = [
        ("Use the summarize-text skill: summarize 'The cat sat on the mat. It was warm. The dog barked.'", {}),
        ("Use the weather-lookup skill for Paris.", {"offline": True}),
        ("Use the prod-database skill to count users.", {}),
    ]
    try:
        for prompt, attrs in prompts:
            print(f"\n=== {prompt}")
            ctx = RequestContext(sid, uuid.uuid4().hex[:6], p, prompt,
                                 Policy(attributes=attrs), approvals=approvals,
                                 rbac=cfg.rbac.hierarchy())
            async for e in rt.run(ctx):
                d = dict(e.data)
                if e.type in ("plan", "gate"):
                    d = {k: d[k] for k in ("verdict", "skill", "reasons", "visible", "hidden") if k in d}
                print(e.type, str(d)[:260])
    finally:
        await adapter.aclose()


asyncio.run(main())
