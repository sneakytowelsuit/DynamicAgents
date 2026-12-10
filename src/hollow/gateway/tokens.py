"""Capability tokens: bind a harness's MCP connection to one hollow session.

`v1.<b64url(json{sid,rid,exp})>.<b64url(HMAC-SHA256(secret, "v1." + payload))>`

Issued by the host (the runtime secret), carried by the harness as `Authorization: Bearer`,
checked by the gateway. Possession proves "this harness process was started by the runtime for
session `sid`". It does not carry authority itself: the gateway still needs a live turn of that
session (ledger, user token, approvals) to do anything. `rid` records the turn that minted it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

DEFAULT_TTL_S = 12 * 3600.0


class TokenError(Exception):
    """Invalid capability token; `str(e)` is safe to show the caller."""


@dataclass(frozen=True)
class Capability:
    session_id: str
    request_id: str
    expires_at: float


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def resolve_secret(secret: str | None = None) -> str:
    """The runtime secret, or a random per-process dev secret (warned: tokens then die with
    the process, which is fine because the harness is a child of it)."""
    s = secret or os.environ.get("HOLLOW_RUNTIME_SECRET")
    if s:
        return s
    log.warning(
        "HOLLOW_RUNTIME_SECRET is not set: using a random per-process secret for gateway "
        "capability tokens (fine for development; set it so tokens survive restarts)."
    )
    return secrets.token_hex(32)


class CapabilityTokens:
    def __init__(self, secret: str, *, ttl_s: float = DEFAULT_TTL_S, clock=time.time):  # type: ignore[no-untyped-def]
        self._key = secret.encode()
        self.ttl_s = ttl_s
        self._clock = clock

    def _mac(self, payload: str) -> str:
        return _b64(hmac.new(self._key, f"v1.{payload}".encode(), hashlib.sha256).digest())

    def issue(self, session_id: str, request_id: str, *, ttl_s: float | None = None) -> str:
        exp = self._clock() + (self.ttl_s if ttl_s is None else ttl_s)
        payload = _b64(json.dumps({"sid": session_id, "rid": request_id, "exp": exp}).encode())
        return f"v1.{payload}.{self._mac(payload)}"

    def verify(self, token: str) -> Capability:
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            raise TokenError("malformed capability token")
        if not hmac.compare_digest(parts[2], self._mac(parts[1])):
            raise TokenError("bad capability token signature")
        try:
            d = json.loads(_unb64(parts[1]))
            cap = Capability(str(d["sid"]), str(d["rid"]), float(d["exp"]))
        except (ValueError, KeyError, TypeError):
            raise TokenError("malformed capability token") from None
        if self._clock() >= cap.expires_at:
            raise TokenError("capability token expired")
        return cap


def peek_expiry(token: str) -> float | None:
    """Unverified `exp` of a token we minted ourselves (the adapter's reconnect decision)."""
    try:
        return float(json.loads(_unb64(token.split(".")[1]))["exp"])
    except Exception:
        return None
