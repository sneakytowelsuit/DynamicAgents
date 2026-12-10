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
        provider: anthropic
        model: claude-haiku-5-5
        threshold: 0.5
        effort: low
        max_tokens: 4096
        api_key_env: ANTHROPIC_API_KEY
        timeout: 30.0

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
    provider = cfg.get("provider", "anthropic")
    if provider != "anthropic":
        log.warning("router: unknown llm provider %r, LLM backend disabled", provider)
        return None
    env = cfg.get("api_key_env", "ANTHROPIC_API_KEY")
    key = os.environ.get(env, "").strip()
    if not key:
        log.warning("router: LLM backend disabled, %s is not set", env)
        return None
    from hollow.router.llm import AnthropicClassifier, LLMRouter

    classifier = AnthropicClassifier(
        model=cfg.get("model", "claude-haiku-5-5"),
        api_key=key,
        effort=cfg.get("effort", "low"),
        max_tokens=int(cfg.get("max_tokens", 4096)),
        timeout=cfg.get("timeout"),
    )
    return LLMRouter(classifier, threshold=float(cfg.get("threshold", default_threshold)))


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
