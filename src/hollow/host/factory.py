"""Production wiring for the agent host: Claude SDK adapter, local skill sources, router."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from hollow.core.config import HollowConfig, import_gate_modules, load_config
from hollow.core.gates import GateEngine, default_registry
from hollow.host.host import AgentHost
from hollow.host.stores import Stores


def build_host(
    config_path: str | Path,
    stores: Stores,
    *,
    config: HollowConfig | None = None,
    with_router: bool = True,
    **adapter_overrides: Any,
) -> AgentHost:
    from hollow.adapters.claude_sdk import ClaudeSDKAdapter
    from hollow.router import build_router

    cfg_path = Path(config_path).resolve()
    config = config or load_config(cfg_path)
    if str(cfg_path.parent) not in sys.path:  # gate_modules resolve relative to the config dir
        sys.path.insert(0, str(cfg_path.parent))
    import_gate_modules(config)
    engine = GateEngine(
        default_registry,
        stores.approvals,
        timeout_s=config.gate_timeout_s,
        default_approvers=config.rbac.default_approvers.to_policy(),
        approval_ttl_s=config.rbac.approval_ttl_s,
        base_uri=config.problems.base_uri,
        standing=stores.standing,  # approvals v2: standing approvals auto-grant
        approvals_config=config.approvals,  # deadlines, summary review, re-request limits
    )
    overrides: dict[str, Any] = dict(adapter_overrides)
    if os.environ.get("HOLLOW_MODEL") and "model" not in overrides:
        overrides["model"] = os.environ["HOLLOW_MODEL"]
    adapter = ClaudeSDKAdapter.from_config(config, engine, **overrides)
    router = build_router(config.router) if with_router else None
    broker, signer = build_identity(config)
    return AgentHost(config, stores, engine, router, adapter, broker=broker, signer=signer)


def build_identity(config: HollowConfig) -> tuple[Any, Any]:
    """(KeycloakCredentialBroker, ActorSigner) from `identity:`; (None, None) when absent."""
    if not config.identity:
        return None, None
    from hollow.identity import ActorSigner, KeycloakCredentialBroker, load_identity_config

    icfg = load_identity_config(config.identity)
    signer = ActorSigner.from_config(icfg.attestation)
    return KeycloakCredentialBroker(icfg, signer=signer), signer
