"""Backend health: classify failures as transient vs configuration, and remember the state.

* **transient**: timeouts, network errors, HTTP 408/409/429/5xx. The backend is still
  considered healthy; the request falls through to the next layer.
* **configuration**: HTTP 400/401/403/404/422 (bad key, unknown model, wrong endpoint, rejected
  request shape), a missing/unrunnable binary, invalid config. The backend is marked
  *degraded* with a reason, logged at ERROR **once** (not per request), and keeps being tried so
  a later success (key fixed, model restored) clears the state and logs recovery.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal

log = logging.getLogger("hollow.router.health")

ErrorKind = Literal["transient", "config"]

_CONFIG_STATUSES = {400, 401, 403, 404, 405, 410, 422}
_CONFIG_HINTS = (
    "unknown model",
    "model not found",
    "invalid api key",
    "invalid x-api-key",
    "authentication",
    "unauthorized",
    "not logged in",
    "please run /login",
    "no such file",
    "permission denied",
)


def status_of(exc: BaseException) -> int | None:
    for attr in ("status", "status_code"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(exc, "response", None)
    v = getattr(resp, "status_code", None)
    return v if isinstance(v, int) else None


def classify_error(exc: BaseException) -> ErrorKind:
    """`config` for errors a retry cannot fix; everything else is `transient`."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "transient"
    if isinstance(exc, (FileNotFoundError, PermissionError, ImportError, NotImplementedError)):
        return "config"
    if type(exc).__name__ in ("CLINotFoundError", "CLIJSONDecodeError"):
        return "config" if type(exc).__name__ == "CLINotFoundError" else "transient"
    status = status_of(exc)
    if status is not None:
        return "config" if status in _CONFIG_STATUSES else "transient"
    if isinstance(exc, (ConnectionError, OSError)):
        return "transient"
    text = str(exc).lower()
    if any(h in text for h in _CONFIG_HINTS):
        return "config"
    return "transient"


def describe(exc: BaseException) -> str:
    status = status_of(exc)
    base = f"{type(exc).__name__}: {exc}"[:300]
    return base if status is None or str(status) in base else f"HTTP {status} {base}"


class HealthTracker:
    """Per-backend state machine: ok <-> degraded(config) with transient failures counted."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.status: Literal["unknown", "ok", "degraded"] = "unknown"
        self.reason: str | None = None
        self.since: float | None = None
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.consecutive_transient = 0
        self.config_failures = 0

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"

    def success(self) -> None:
        if self.degraded:
            log.warning("router backend %s recovered (was: %s)", self.name, self.reason)
        self.status, self.reason, self.since = "ok", None, None
        self.last_ok = time.time()
        self.consecutive_transient = 0

    def failure(self, exc: BaseException) -> ErrorKind:
        kind = classify_error(exc)
        msg = describe(exc)
        self.last_error = msg
        if kind == "config":
            self.config_failures += 1
            if not self.degraded or self.reason != msg:  # once per (new) reason
                log.error(
                    "router backend %s misconfigured, degraded and falling back: %s",
                    self.name,
                    msg,
                )
            if not self.degraded:
                self.since = time.time()
            self.status, self.reason = "degraded", msg
        else:
            self.consecutive_transient += 1
            log.warning("router backend %s transient failure: %s", self.name, msg)
        return kind

    def mark_config_error(self, reason: str) -> None:
        """A configuration problem found without a request (missing key/binary)."""
        if not self.degraded or self.reason != reason:
            log.error("router backend %s misconfigured: %s", self.name, reason)
        if not self.degraded:
            self.since = time.time()
        self.status, self.reason, self.last_error = "degraded", reason, reason

    def snapshot(self, **extra: Any) -> dict[str, Any]:
        d: dict[str, Any] = {
            "status": self.status,
            "reason": self.reason,
            "since": self.since,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
            "consecutive_transient_failures": self.consecutive_transient,
        }
        d.update(extra)
        return d
