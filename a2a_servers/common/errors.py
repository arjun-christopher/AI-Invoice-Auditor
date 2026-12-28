"""Typed A2A JSON-RPC 2.0 error hierarchy and secret-safe exception mapping.

Raw Python stack traces, database DSNs, Bearer tokens, and AWS credentials are
never serialized onto the wire (see docs/features/a2a_protocol.md).
"""
from __future__ import annotations

from typing import Any, NoReturn

from a2a.utils.errors import (
    A2AError,
    InvalidParamsError,
    PushNotificationNotSupportedError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from pydantic import ValidationError

from core_agents.rag_agents.sql_tool import UnsafeSQLError
from config.logging_utils import sanitize_log_message
from integrations.erp_client import ErpUnavailableError
from mcp_servers.common.schemas import DependencyUnavailableError, ScopeAuthorizationError, ToolValidationError


class A2ADomainError(RuntimeError):
    """Base typed A2A error with JSON-RPC code, domain code, HTTP status, and retryability."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "A2A_ERROR",
        jsonrpc_code: int = -32000,
        http_status: int = 500,
        retryable: bool = False,
    ) -> None:
        """Initialize the domain error with a sanitized message, wire codes, HTTP status, and retry flag."""
        super().__init__(sanitize_log_message(message))
        self.code = code
        self.jsonrpc_code = jsonrpc_code
        self.http_status = http_status
        self.retryable = retryable

    def to_error_data(self) -> dict[str, Any]:
        """Serialize this error into a JSON-compatible dictionary for JSON-RPC ``error.data``."""
        return {
            "code": self.code,
            "message": str(self),
            "jsonrpc_code": self.jsonrpc_code,
            "retryable": self.retryable,
        }


class A2AAuthError(A2ADomainError):
    """Missing, expired, or invalid Bearer token (HTTP 401 / JSON-RPC -32001)."""

    def __init__(self, message: str = "Unauthorized A2A request") -> None:
        """Initialize a non-retryable 401/``UNAUTHORIZED`` authentication error."""
        super().__init__(message, code="UNAUTHORIZED", jsonrpc_code=-32001, http_status=401, retryable=False)


class A2AScopeError(A2ADomainError):
    """Authenticated caller lacks permission for the target agent or skill (HTTP 403 / -32003)."""

    def __init__(self, message: str = "Forbidden A2A skill invocation") -> None:
        """Initialize a non-retryable 403/``FORBIDDEN`` authorization error."""
        super().__init__(message, code="FORBIDDEN", jsonrpc_code=-32003, http_status=403, retryable=False)


class A2APayloadTooLargeError(A2ADomainError):
    """A2A request exceeded A2A_MAX_REQUEST_BYTES (HTTP 413 / -32600)."""

    def __init__(self, message: str = "A2A request payload exceeds maximum size") -> None:
        """Initialize a non-retryable 413/``PAYLOAD_TOO_LARGE`` request-size error."""
        super().__init__(message, code="PAYLOAD_TOO_LARGE", jsonrpc_code=-32600, http_status=413, retryable=False)


class A2ABackpressureError(A2ADomainError):
    """Concurrent in-flight task limit reached (HTTP 429 / -32029)."""

    def __init__(self, message: str = "A2A worker concurrency limit reached; retry later") -> None:
        """Initialize a retryable 429/``RATE_LIMITED`` concurrency backpressure error."""
        super().__init__(message, code="RATE_LIMITED", jsonrpc_code=-32029, http_status=429, retryable=True)


class A2ATransportError(A2ADomainError):
    """Transient HTTP/SSE transport, timeout, or circuit-open error (-32099)."""

    def __init__(self, message: str = "Remote A2A agent unreachable", *, retryable: bool = True) -> None:
        """Initialize a 503/``AGENT_UNAVAILABLE`` transport error with configurable retryability."""
        super().__init__(message, code="AGENT_UNAVAILABLE", jsonrpc_code=-32099, http_status=503, retryable=retryable)


def sanitize_error_text(text: str, *, max_len: int = 500) -> str:
    """Strip newlines/tracebacks and redact secrets before emitting an A2A error string."""
    cleaned = sanitize_log_message(str(text or "")).strip()
    # Never leak multi-line Python tracebacks
    if "Traceback (most recent call last)" in cleaned:
        cleaned = cleaned.splitlines()[-1].strip()
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def map_exception_to_a2a_error(exc: BaseException) -> dict[str, Any]:
    """Convert any internal exception to a sanitized, typed A2A JSON-RPC error descriptor."""
    if isinstance(exc, A2ADomainError):
        return {
            "jsonrpc_code": exc.jsonrpc_code,
            "http_status": exc.http_status,
            "code": exc.code,
            "message": sanitize_error_text(str(exc)),
            "retryable": exc.retryable,
        }
    if isinstance(exc, ErpUnavailableError):
        return {
            "jsonrpc_code": -32053,
            "http_status": 503,
            "code": "ERP_UNAVAILABLE",
            "message": sanitize_error_text(str(exc) or "mock-erp service unavailable"),
            "retryable": False,
        }
    if isinstance(exc, UnsafeSQLError):
        return {
            "jsonrpc_code": -32040,
            "http_status": 400,
            "code": "UNSAFE_SQL",
            "message": sanitize_error_text(str(exc) or "unsafe SQL query blocked"),
            "retryable": False,
        }
    if isinstance(exc, ScopeAuthorizationError):
        return {
            "jsonrpc_code": -32003,
            "http_status": 403,
            "code": "FORBIDDEN",
            "message": sanitize_error_text(str(exc)),
            "retryable": False,
        }
    if isinstance(exc, TaskNotFoundError):
        return {
            "jsonrpc_code": -32001,
            "http_status": 404,
            "code": "TASK_NOT_FOUND",
            "message": sanitize_error_text(str(exc) or "Task not found"),
            "retryable": False,
        }
    if isinstance(exc, TaskNotCancelableError):
        return {
            "jsonrpc_code": -32002,
            "http_status": 409,
            "code": "TASK_NOT_CANCELABLE",
            "message": sanitize_error_text(str(exc) or "Task cannot be canceled"),
            "retryable": False,
        }
    if isinstance(exc, PushNotificationNotSupportedError):
        return {
            "jsonrpc_code": -32003,
            "http_status": 400,
            "code": "PUSH_NOT_SUPPORTED",
            "message": sanitize_error_text(str(exc) or "Push notifications are not supported"),
            "retryable": False,
        }
    if isinstance(exc, UnsupportedOperationError):
        return {
            "jsonrpc_code": -32004,
            "http_status": 400,
            "code": "UNSUPPORTED_OPERATION",
            "message": sanitize_error_text(str(exc) or "Unsupported operation"),
            "retryable": False,
        }
    if isinstance(exc, (ToolValidationError, ValidationError, InvalidParamsError, ValueError, FileNotFoundError)):
        return {
            "jsonrpc_code": -32602,
            "http_status": 400,
            "code": "INVALID_PARAMS",
            "message": sanitize_error_text(str(exc) or "Invalid parameters"),
            "retryable": False,
        }
    if isinstance(exc, (DependencyUnavailableError, TimeoutError)):
        return {
            "jsonrpc_code": -32099,
            "http_status": 503,
            "code": "AGENT_UNAVAILABLE",
            "message": sanitize_error_text(str(exc) or "Downstream dependency unavailable"),
            "retryable": True,
        }
    if isinstance(exc, A2AError):
        return {
            "jsonrpc_code": -32000,
            "http_status": 500,
            "code": type(exc).__name__.upper(),
            "message": sanitize_error_text(str(exc)),
            "retryable": False,
        }
    return {
        "jsonrpc_code": -32603,
        "http_status": 500,
        "code": "INTERNAL_ERROR",
        "message": sanitize_error_text(f"{type(exc).__name__}: {exc}"),
        "retryable": False,
    }


def make_jsonrpc_error_response(
    request_id: str | int | None,
    *,
    jsonrpc_code: int,
    message: str,
    code: str,
    retryable: bool = False,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error envelope with typed ``error.data`` metadata."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": jsonrpc_code,
            "message": sanitize_error_text(message),
            "data": {
                "code": code,
                "retryable": retryable,
            },
        },
    }


def raise_from_a2a_error(code: str, message: str) -> NoReturn:
    """Reconstruct typed Python domain exceptions from A2A error metadata.

    Domain errors (ERP_UNAVAILABLE, UNSAFE_SQL, UNAUTHORIZED, FORBIDDEN, INVALID_PARAMS)
    are raised directly so callers never mask them via local fallback.
    """
    norm = (code or "").strip().upper()
    msg = sanitize_error_text(message or norm or "A2A error")
    if norm == "ERP_UNAVAILABLE":
        raise ErpUnavailableError(msg)
    if norm == "UNSAFE_SQL":
        raise UnsafeSQLError(msg)
    if norm == "UNAUTHORIZED":
        raise A2AAuthError(msg)
    if norm == "FORBIDDEN":
        raise A2AScopeError(msg)
    if norm == "INVALID_PARAMS":
        raise ToolValidationError(msg)
    if norm == "PAYLOAD_TOO_LARGE":
        raise A2APayloadTooLargeError(msg)
    if norm == "RATE_LIMITED":
        raise A2ABackpressureError(msg)
    if norm == "AGENT_UNAVAILABLE":
        raise A2ATransportError(msg, retryable=True)
    raise A2ADomainError(msg, code=norm or "A2A_ERROR", retryable=False)
