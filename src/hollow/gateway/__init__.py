"""hollow MCP gateway (docs/phase3-gateway-identity.md)."""

from hollow.gateway.app import SKILLS, Gateway, args_digest, tool_full_name
from hollow.gateway.session import SessionHandle, SessionProvider
from hollow.gateway.skilltools import SkillTool, discover, tool_name
from hollow.gateway.tokens import (
    Capability,
    CapabilityTokens,
    TokenError,
    peek_expiry,
    resolve_secret,
)

__all__ = [
    "SKILLS",
    "Capability",
    "CapabilityTokens",
    "Gateway",
    "SessionHandle",
    "SessionProvider",
    "SkillTool",
    "TokenError",
    "args_digest",
    "discover",
    "peek_expiry",
    "resolve_secret",
    "tool_full_name",
    "tool_name",
]
