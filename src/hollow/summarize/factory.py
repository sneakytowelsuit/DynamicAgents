"""Summarizer from `approvals.summarizer` in hollow.yaml.

    summarizer:
      provider: auto          # auto | anthropic | claude_cli | template   (missing/{} = template)
      model: claude-haiku-5-5
      timeout: 30
      max_tokens: 200
      api_key_env: ANTHROPIC_API_KEY
      cli_path_env: HOLLOW_CLAUDE_CLI

`auto` mirrors the router's LLM backend: the API when the key env var is set, else the Claude CLI
when it is usable, else the template. Never raises: a misconfigured provider degrades to the
template (logged).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from hollow.core.types import Summarizer
from hollow.summarize.llm import AnthropicCompleter, CLICompleter, LLMSummarizer
from hollow.summarize.template import TemplateSummarizer

log = logging.getLogger(__name__)


def build_summarizer(config: Mapping[str, Any] | None) -> Summarizer:
    cfg = dict(config or {})
    provider = cfg.get("provider", "template" if not cfg else "auto")
    if provider == "template":
        return TemplateSummarizer()
    if provider not in ("auto", "anthropic", "claude_cli"):
        log.error("summarizer: unknown provider %r; using the template", provider)
        return TemplateSummarizer()
    from hollow.router.factory import _bundled_cli_present  # same discovery as the router

    env = cfg.get("api_key_env", "ANTHROPIC_API_KEY")
    key = os.environ.get(env, "").strip()
    cli_env = cfg.get("cli_path_env", "HOLLOW_CLAUDE_CLI")
    cli = os.environ.get(cli_env, "").strip()
    cli_ok = (os.path.isfile(cli) and os.access(cli, os.X_OK)) if cli else _bundled_cli_present()
    if provider == "auto":
        provider = "anthropic" if key else "claude_cli" if cli_ok else "none"
    model = str(cfg.get("model", "claude-haiku-5-5"))
    timeout = float(cfg.get("timeout", 30.0))
    if provider == "anthropic" and key:
        comp: Any = AnthropicCompleter(
            model=model, api_key=key, max_tokens=int(cfg.get("max_tokens", 200)), timeout=timeout
        )
    elif provider == "claude_cli" and cli_ok:
        comp = CLICompleter(model=model, cli_path=cli or None)
    else:
        log.warning("summarizer: provider %r is not usable here; using the template", provider)
        return TemplateSummarizer()
    return LLMSummarizer(comp, timeout=timeout, model=model)
