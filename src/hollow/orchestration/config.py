"""Orchestrator selection config (`orchestrator:` in hollow.yaml).

    orchestrator:
      kind: outbox            # outbox (default) | temporal
      temporal:
        address: localhost:7233
        namespace: default
        task_queue: hollow
        embed_worker: true     # run the Temporal worker inside the API process

HollowConfig (core/config.py) should declare
    orchestrator: OrchestratorConfig = Field(default_factory=OrchestratorConfig)
Until then `config_from_env` lets the app select it with HOLLOW_ORCHESTRATOR=temporal.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class TemporalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: str = "localhost:7233"
    namespace: str = "default"
    task_queue: str = "hollow"
    # True: the API process also hosts the Temporal worker (simplest; reminder notifications
    # need it, see docs/temporal.md). False: run `hollow-temporal-worker` separately.
    embed_worker: bool = True
    # How often the relay polls the outbox, and how often pending approvals are reconciled
    # into lifecycle workflows (safety net for approvals created by the runtime process).
    relay_poll_s: float = Field(default=1.0, gt=0)
    reconcile_s: float = Field(default=30.0, gt=0)


class OrchestratorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["outbox", "temporal"] = "outbox"
    temporal: TemporalConfig = Field(default_factory=TemporalConfig)


def config_from_env(cfg: Any = None) -> OrchestratorConfig:
    """`cfg.orchestrator` (hollow.yaml) as the base, with env overrides on top, so a deployment
    can switch with HOLLOW_ORCHESTRATOR / HOLLOW_TEMPORAL_* without editing hollow.yaml."""
    base = getattr(cfg, "orchestrator", None)
    if not isinstance(base, OrchestratorConfig):
        base = OrchestratorConfig()
    env = os.environ
    t = base.temporal
    temporal = t.model_copy(
        update={
            k: v
            for k, v in {
                "address": env.get("HOLLOW_TEMPORAL_ADDRESS"),
                "namespace": env.get("HOLLOW_TEMPORAL_NAMESPACE"),
                "task_queue": env.get("HOLLOW_TEMPORAL_TASK_QUEUE"),
                "embed_worker": (
                    env["HOLLOW_TEMPORAL_EMBED_WORKER"] != "0"
                    if "HOLLOW_TEMPORAL_EMBED_WORKER" in env
                    else None
                ),
            }.items()
            if v is not None
        }
    )
    kind = env.get("HOLLOW_ORCHESTRATOR") or base.kind
    return base.model_copy(update={"kind": kind, "temporal": temporal})
