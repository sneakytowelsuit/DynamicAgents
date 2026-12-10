"""Build a Router from the opaque `router:` section of hollow.yaml.

Schema (every key optional; an empty/missing section or ``kind: none`` -> no router)::

    router:
      kind: layered            # layered | triggers | jev | llm | none   (default layered)
      threshold: 0.5           # default P threshold for jev and llm backends
      layered:
        small_prompt_tokens: 2000   # prompts below this (chars/4) go to Jev, else the LLM
        jev_timeout: 5.0            # seconds
        llm_timeout: 20.0
      jev:
        enabled: true
        model: jev-latest
        strategy: per_skill         # per_skill (multi-label) | single_choice
        threshold: 0.5              # overrides router.threshold
        top_k: 3                    # single_choice only
        batch_size: 64              # questions per request (per_skill)
        api_key_env: TYPESAFE_API_KEY
        base_url: null
        timeout: 10.0               # HTTP timeout
      llm:
        enabled: true
        provider: auto              # auto | anthropic | claude_cli
        model: claude-haiku-5-5
        threshold: 0.5
        effort: low
        max_tokens: 4096
        api_key_env: ANTHROPIC_API_KEY
        timeout: 30.0               # seconds (claude_cli is slower; 30 is sensible)
        cli_path_env: HOLLOW_CLAUDE_CLI   # claude_cli only: env var naming the claude binary

``provider: auto`` uses the Anthropic API when ``api_key_env`` is set, else the Claude CLI
(subscription login) when ``cli_path_env`` names an executable, or, if that variable is unset,
when the claude-agent-sdk wheel's bundled CLI is present (containers). Otherwise the backend is
disabled.

A backend whose API key env var is unset is disabled with a warning (never a crash). The
trigger layer is always present in ``layered``. Requesting a single backend whose key is
missing degrades to triggers-only.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from hollow.core.types import Router
from hollow.router.layered import LayeredRouter
from hollow.router.triggers import TriggerRouter

log = logging.getLogger(__name__)


def _build_jev(cfg: Mapping[str, Any], default_threshold: float) -> Router | None:
    if not cfg.get("enabled", True):
        return None
    env = cfg.get("api_key_env", "TYPESAFE_API_KEY")
    key = os.environ.get(env, "").strip()
    if not key:
        log.warning("router: Jev disabled, %s is not set", env)
        return None
    from hollow.router.jev import JevRouter

    return JevRouter(
        model=cfg.get("model", "jev-latest"),
        threshold=float(cfg.get("threshold", default_threshold)),
        strategy=cfg.get("strategy", "per_skill"),
        top_k=int(cfg.get("top_k", 3)),
        batch_size=int(cfg.get("batch_size", 64)),
        api_key=key,
        base_url=cfg.get("base_url"),
        timeout=cfg.get("timeout"),
    )


def _build_llm(cfg: Mapping[str, Any], default_threshold: float) -> Router | None:
    if not cfg.get("enabled", True):
        return None
    provider = cfg.get("provider", "auto")
    if provider not in ("auto", "anthropic", "claude_cli"):
        log.warning("router: unknown llm provider %r, LLM backend disabled", provider)
        return None
    env = cfg.get("api_key_env", "ANTHROPIC_API_KEY")
    key = os.environ.get(env, "").strip()
    cli_env = cfg.get("cli_path_env", "HOLLOW_CLAUDE_CLI")
    cli = os.environ.get(cli_env, "").strip()
    if cli:
        cli_ok = os.access(cli, os.X_OK) and os.path.isfile(cli)
    else:
        # No explicit binary (e.g. in the docker image): use the claude CLI bundled in the
        # claude-agent-sdk wheel. cli=None lets the SDK locate it itself. (On NixOS the bundled
        # binary can't run; the dev shell always sets HOLLOW_CLAUDE_CLI, so this path isn't hit.)
        cli_ok = _bundled_cli_present()
        cli = None
    if provider == "auto":
        provider = "anthropic" if key else "claude_cli" if cli_ok else "none"
    model = cfg.get("model", "claude-haiku-5-5")
    threshold = float(cfg.get("threshold", default_threshold))
    from hollow.router.llm import LLMRouter

    if provider == "anthropic":
        if not key:
            log.warning("router: LLM backend disabled, %s is not set", env)
            return None
        from hollow.router.llm import AnthropicClassifier

        classifier: Any = AnthropicClassifier(
            model=model,
            api_key=key,
            effort=cfg.get("effort", "low"),
            max_tokens=int(cfg.get("max_tokens", 4096)),
            timeout=cfg.get("timeout"),
        )
    elif provider == "claude_cli":
        if not cli_ok:
            log.warning("router: LLM backend disabled, %s is not an executable", cli_env)
            return None
        from hollow.router.claude_cli import ClaudeCLIClassifier

        classifier = ClaudeCLIClassifier(
            model=model, cli_path=cli, timeout=float(cfg.get("timeout", 30.0))
        )
    else:
        log.warning("router: LLM backend disabled, neither %s nor %s is usable", env, cli_env)
        return None
    return LLMRouter(classifier, threshold=threshold)


def build_router(config: Mapping[str, Any] | None) -> Router | None:
    if not config:
        return None
    kind = config.get("kind", "layered")
    if kind == "none":
        return None
    if kind not in ("layered", "triggers", "jev", "llm"):
        raise ValueError(f"router.kind must be layered|triggers|jev|llm|none, got {kind!r}")
    threshold = float(config.get("threshold", 0.5))
    if kind == "triggers":
        return TriggerRouter()
    jev = _build_jev(config.get("jev") or {}, threshold) if kind in ("layered", "jev") else None
    llm = _build_llm(config.get("llm") or {}, threshold) if kind in ("layered", "llm") else None
    if kind == "jev":
        return jev or TriggerRouter()
    if kind == "llm":
        return llm or TriggerRouter()
    lay = config.get("layered") or {}
    return LayeredRouter(
        jev=jev,
        llm=llm,
        small_prompt_tokens=int(lay.get("small_prompt_tokens", 2000)),
        jev_timeout=float(lay.get("jev_timeout", 5.0)),
        llm_timeout=float(lay.get("llm_timeout", 20.0)),
    )


def _bundled_cli_present() -> bool:
    try:
        import claude_agent_sdk
    except ImportError:
        return False
    bundled = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", "claude")
    return os.path.isfile(bundled) and os.access(bundled, os.X_OK)
