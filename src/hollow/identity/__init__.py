"""Identity: Keycloak-backed CredentialBroker, actor attestation, config. See docs/identity.md."""

from hollow.identity.attestation import JWKS_PATH, ActorSigner, jwks_app, verify_attestation
from hollow.identity.broker import KeycloakCredentialBroker, StaticCredentialBroker
from hollow.identity.config import IdentityConfig, load_identity_config
from hollow.identity.problems import (
    PROBLEM_CREDENTIAL_UNAVAILABLE,
    PROBLEM_WAITING_FOR_USER,
    credential_unavailable,
    waiting_for_user,
)

__all__ = [
    "JWKS_PATH",
    "ActorSigner",
    "jwks_app",
    "verify_attestation",
    "KeycloakCredentialBroker",
    "StaticCredentialBroker",
    "IdentityConfig",
    "load_identity_config",
    "PROBLEM_CREDENTIAL_UNAVAILABLE",
    "PROBLEM_WAITING_FOR_USER",
    "credential_unavailable",
    "waiting_for_user",
]
