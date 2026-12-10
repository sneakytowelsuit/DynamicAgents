"""Pick the orchestrator from config. Temporal is imported lazily (optional extra)."""

from __future__ import annotations

from typing import Any

from hollow.core.types import RuntimeClient
from hollow.host.stores import Stores
from hollow.orchestration.base import Orchestrator
from hollow.orchestration.config import OrchestratorConfig
from hollow.orchestration.outbox import OutboxOrchestrator


def build_orchestrator(
    cfg: OrchestratorConfig,
    *,
    stores: Stores,
    client: RuntimeClient,
    cp: Any,
    worker: Any,
    sweep_interval_s: float,
) -> Orchestrator:
    if cfg.kind == "outbox":
        return OutboxOrchestrator(worker, cp, sweep_interval_s=sweep_interval_s)
    try:
        from hollow.orchestration.temporal import TemporalOrchestrator
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "orchestrator.kind=temporal needs the extra: uv sync --extra temporal"
        ) from e
    return TemporalOrchestrator(
        stores, client, cfg.temporal, deliver_reminders=cp.deliver_reminders
    )
