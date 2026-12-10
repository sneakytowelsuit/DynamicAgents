"""Typed errors raised by the agent runtime (mapped to HTTP codes by the REST layers)."""

from __future__ import annotations


class HostError(Exception):
    http_status = 500


class Busy(HostError):
    """Another turn holds the session lease. Retryable (HTTP 409)."""

    http_status = 409


class NotOwner(HostError):
    """The invoking principal is not the session's owner (HTTP 403)."""

    http_status = 403


class SessionNotFound(HostError):
    """A continuation (approval/resume) for a session this runtime has never seen (HTTP 404)."""

    http_status = 404


class BadRequest(HostError):
    http_status = 400
