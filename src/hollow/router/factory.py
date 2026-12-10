"""Build a Router from the opaque `router:` section of hollow.yaml.

Schema (every key optional; an empty/missing section or ``kind: none`` -> no router)::

    router:
      kind: layered            # layered | triggers | jev | llm | none   (default layered)
      threshold: 0.5           # default P threshold for jev and llm backends
      probe_on_start: null     # true/false forces the start-up probe for jev AND llm (see below)
      layered:
        # Jev is primary for every prompt whose estimated size (chars/4) fits; the LLM answers
        # larger prompts and any prompt Jev fails or times out on. `auto` (default) =
        #   jev_context_tokens - jev_safety_margin_tokens - per-skill question overhead.
        jev_max_prompt_tokens: auto   # or an int
        jev_context_tokens: 32000
        jev_safety_margin_tokens: 4000   # chars/4 is rough; code/non-English tokenize denser
        trigger_mode: fallback      # fallback: trigger hits only count if no model answered;
                                    # union: always merged in (fooled by name-mention traps)
        jev_timeout: 5.0            # seconds
        llm_timeout: 20.0
        small_prompt_tokens: null   # DEPRECATED alias of jev_max_prompt_tokens (warns)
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
        probe_on_start: true        # one tiny Choice call at start-up to verify key/model/endpoint
      llm:
        enabled: true
        provider: auto              # auto | anthropic | claude_cli
        model: claude-haiku-5-5
        threshold: 0.5
        effort: low
        max_tokens: 4096
        api_key_env: ANTHROPIC_API_KEY
        timeout: 30.0               # seconds (claude_cli is slower; 30 is sensible)
        probe_on_start: false       # a probe is a billable model call; key/binary checks always run
        cli_path_env: HOLLOW_CLAUDE_CLI   # claude_cli only: env var naming the claude binary

``provider: auto`` uses the Anthropic API when ``api_key_env`` is set, else the Claude CLI
(subscription login) when ``cli_path_env`` names an executable, or, if that variable is unset,
when the claude-agent-sdk wheel's bundled CLI is present (containers). Otherwise the backend is
disabled.

A backend whose API key env var is unset is disabled with an ERROR log (never a crash) and
reported as degraded by ``router.health()``. Backend failures are classified (transient vs
configuration, see ``hollow.router.health``); configuration failures log ERROR once and mark the
backend degraded while requests keep falling back. The trigger layer is always present in
``layered``. Requesting a single backend whose key is
missing degrades to triggers-only.
"""

from __future__ import annotations

import logging
import os
import warnings
from collections.abc import Mapping
from typing import Any

from hollow.core.types import Router
from hollow.router.layered import JEV_CONTEXT_TOKENS, JEV_SAFETY_MARGIN_TOKENS, LayeredRouter
from hollow.router.triggers import TriggerRouter

log = logging.getLogger(__name__)


def _build_jev(
    cfg: Mapping[str, Any],
    default_threshold: float,
    disabled: dict[str, str],
    probe: bool | None = None,
) -> Router | None:
    if not cfg.get("enabled", True):
        return None
    env = cfg.get("api_key_env", "TYPESAFE_API_KEY")
    key = os.environ.get(env, "").strip()
    if not key:
        log.error("router: Jev disabled, %s is not set", env)
        disabled["jev"] = f"{env} is not set"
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
        probe_on_start=bool(cfg.get("probe_on_start", True) if probe is None else probe),
    )


def _build_llm(
    cfg: Mapping[str, Any],
    default_threshold: float,
    disabled: dict[str, str],
    probe: bool | None = None,
) -> Router | None:
    if not cfg.get("enabled", True):
        return None
    provider = cfg.get("provider", "auto")
    if provider not in ("auto", "anthropic", "claude_cli"):
        log.error("router: unknown llm provider %r, LLM backend disabled", provider)
        disabled["llm"] = f"unknown llm provider {provider!r}"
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
            log.error("router: LLM backend disabled, %s is not set", env)
            disabled["llm"] = f"{env} is not set"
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
            log.error("router: LLM backend disabled, %s is not an executable", cli_env)
            disabled["llm"] = f"{cli_env}={cli!r} is not an executable"
            return None
        from hollow.router.claude_cli import ClaudeCLIClassifier

        classifier = ClaudeCLIClassifier(
            model=model, cli_path=cli, timeout=float(cfg.get("timeout", 30.0))
        )
    else:
        log.error("router: LLM backend disabled, neither %s nor %s is usable", env, cli_env)
        disabled["llm"] = f"neither {env} nor {cli_env} is usable"
        return None
    return LLMRouter(
        classifier,
        threshold=threshold,
        probe_on_start=bool(cfg.get("probe_on_start", False) if probe is None else probe),
    )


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
    disabled: dict[str, str] = {}
    probe = config.get("probe_on_start")
    probe = None if probe is None else bool(probe)
    jev = (
        _build_jev(config.get("jev") or {}, threshold, disabled, probe)
        if kind in ("layered", "jev")
        else None
    )
    llm = (
        _build_llm(config.get("llm") or {}, threshold, disabled, probe)
        if kind in ("layered", "llm")
        else None
    )
    if kind == "jev":
        return jev or TriggerRouter()
    if kind == "llm":
        return llm or TriggerRouter()
    lay = config.get("layered") or {}
    limit = lay.get("jev_max_prompt_tokens", "auto")
    if "small_prompt_tokens" in lay and lay["small_prompt_tokens"] is not None:
        msg = (
            "router.layered.small_prompt_tokens is deprecated; use jev_max_prompt_tokens "
            "(Jev is now primary for every prompt that fits its context)"
        )
        log.warning(msg)
        warnings.warn(msg, DeprecationWarning, stacklevel=2)
        if limit in (None, "auto"):
            limit = lay["small_prompt_tokens"]
    return LayeredRouter(
        jev=jev,
        llm=llm,
        jev_max_prompt_tokens=None if limit in (None, "auto") else int(limit),
        jev_context_tokens=int(lay.get("jev_context_tokens", JEV_CONTEXT_TOKENS)),
        jev_safety_margin_tokens=int(lay.get("jev_safety_margin_tokens", JEV_SAFETY_MARGIN_TOKENS)),
        jev_timeout=float(lay.get("jev_timeout", 5.0)),
        llm_timeout=float(lay.get("llm_timeout", 20.0)),
        disabled=disabled,
        trigger_mode=str(lay.get("trigger_mode", "fallback")),
    )


def _bundled_cli_present() -> bool:
    try:
        import claude_agent_sdk
    except ImportError:
        return False
    bundled = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", "claude")
    return os.path.isfile(bundled) and os.access(bundled, os.X_OK)
