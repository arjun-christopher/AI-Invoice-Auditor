"""Shared A2A protocol primitives: schemas, typed errors, auth/RBAC, SSRF-hardened push,
durable PostgreSQL task store, middleware, and correlation telemetry."""
from __future__ import annotations

from a2a_servers.common.errors import (
    A2AAuthError,
    A2ABackpressureError,
    A2ADomainError,
    A2APayloadTooLargeError,
    A2AScopeError,
    A2ATransportError,
    map_exception_to_a2a_error,
    raise_from_a2a_error,
)

__all__ = [
    "A2AAuthError",
    "A2ABackpressureError",
    "A2ADomainError",
    "A2APayloadTooLargeError",
    "A2AScopeError",
    "A2ATransportError",
    "map_exception_to_a2a_error",
    "raise_from_a2a_error",
]
