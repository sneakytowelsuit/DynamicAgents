"""`identity:` config section.

HollowConfig (core/config.py) is strict and owned by core, so this model is standalone. The lead
adds one field to HollowConfig:

    identity: dict[str, Any] | None = None      # parsed with hollow.identity.load_identity_config

Example hollow.yaml:

    identity:
      issuer: http://localhost:8180/realms/hollow
      runtime_client_id: hollow-runtime
      runtime_secret_env: HOLLOW_RUNTIME_CLIENT_SECRET      # NAME of an env var, never the value
      agent_client_id: hollow-agent
      agent_secret_env: HOLLOW_AGENT_CLIENT_SECRET
      attestation: {ttl_s: 120}

Secrets: config holds env var NAMES. The dev defaults (matching keycloak/realm-hollow.json) apply
only when the env var is unset AND `allow_dev_secrets` is true (the default, since this is a dev
stack). Set it false in production so a missing secret is an error rather than a known password.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

DEV_RUNTIME_SECRET = "hollow-runtime-dev-secret"
DEV_AGENT_SECRET = "hollow-agent-dev-secret"


class AttestationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alg: str = "ES256"  # ES256 (P-256 EC key). Compact, widely supported by JWT libraries.
    key_env: str = "HOLLOW_ACTOR_KEY"  # env var holding a PEM private key (inline PEM text)
    key_file: str = ".state/identity/actor-key.pem"  # dev fallback: generated here if missing
    issuer: str = "hollow-runtime"  # `iss` of the attestation
    ttl_s: int = Field(120, ge=5, le=3600)  # short: it only needs to outlive one tool call
    header: str = "X-Hollow-Actor"


class IdentityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issuer: str  # e.g. http://localhost:8180/realms/hollow
    token_endpoint: str | None = None  # default: <issuer>/protocol/openid-connect/token
    runtime_client_id: str = "hollow-runtime"
    runtime_secret_env: str = "HOLLOW_RUNTIME_CLIENT_SECRET"
    agent_client_id: str = "hollow-agent"
    agent_secret_env: str = "HOLLOW_AGENT_CLIENT_SECRET"
    allow_dev_secrets: bool = True
    expiry_skew_s: float = 30.0  # refresh this long before exp
    timeout_s: float = 10.0
    attestation: AttestationConfig = Field(default_factory=AttestationConfig)

    @property
    def token_url(self) -> str:
        return self.token_endpoint or (self.issuer.rstrip("/") + "/protocol/openid-connect/token")

    def _secret(self, env_name: str, dev_default: str, who: str) -> str:
        v = os.environ.get(env_name)
        if v:
            return v
        if self.allow_dev_secrets:
            return dev_default
        raise ValueError(f"identity: env var {env_name} ({who} client secret) is not set")

    def runtime_secret(self) -> str:
        return self._secret(self.runtime_secret_env, DEV_RUNTIME_SECRET, "runtime")

    def agent_secret(self) -> str:
        return self._secret(self.agent_secret_env, DEV_AGENT_SECRET, "agent")


def load_identity_config(raw: Mapping[str, Any] | None) -> IdentityConfig:
    if not raw:
        raise ValueError("identity: section missing (need at least `issuer`)")
    return IdentityConfig.model_validate(dict(raw))
