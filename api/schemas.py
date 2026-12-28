"""API request/response models. HumanDecision (domain) is reused as the
decision request body, so the API and the graph validate identically."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr


class HealthResponse(BaseModel):
    """Liveness and readiness payload returned by ``/health/live`` and ``/health``."""

    status: str
    dependencies: dict[str, bool] = Field(default_factory=dict)
    monitor_alive: bool | None = None
    email_monitor_alive: bool | None = None
    email_accounts_count: int | None = None
    guardrails: dict[str, Any] | None = None
    observability: dict[str, Any] | None = None


class RunResult(BaseModel):
    """Workflow execution outcome returned by decision and revalidation endpoints."""

    invoice_id: str | None
    thread_id: str
    status: str | None
    awaiting_review: bool
    review: dict[str, Any] | None = None
    final_decision: str | None = None
    index_status: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class RevalidateRequest(BaseModel):
    """Request body for ``POST /invoices/{invoice_id}/revalidate``."""

    requested_by: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(None, max_length=2000)


class ChatMessage(BaseModel):
    """Single user or assistant turn included in conversational query history."""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class QueryRequest(BaseModel):
    """Request payload for natural-language audit queries via ``/query`` and ``/query/stream``."""

    question: str = Field(min_length=1, max_length=1000)
    invoice_id: str | None = Field(None, pattern=r"^[0-9a-fA-F-]{36}$")
    vendor: str | None = Field(None, max_length=200)
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)


class QueryResponse(BaseModel):
    """Structured answer payload returned by the SQL/RAG query pipeline."""

    answer: str | None
    route: str | None
    answer_source: str | None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    sql: str | None = None
    reflection_scores: dict[str, float] = Field(default_factory=dict)
    low_confidence: bool = False
    failed: bool = False
    trace_id: str | None = None


class ReindexRequest(BaseModel):
    """Request body for ``POST /admin/reindex`` targeting one invoice or all indexable invoices."""

    invoice_id: str | None = Field(None, description="omit to rebuild the whole index from Postgres")


class ScanResponse(BaseModel):
    """Response payload for ``POST /invoices/scan`` reporting submitted file count."""

    submitted: int


class PushSubscriptionRequest(BaseModel):
    """Request body for registering a webhook push subscription under ``/a2a/push/subscriptions``."""

    name: str = Field(default="", max_length=128)
    url: str = Field(min_length=8, max_length=2048)
    events: list[str] = Field(default_factory=lambda: ["*"], max_length=32)
    token: str | None = Field(default=None, max_length=512)
    auth_scheme: str | None = Field(default=None, max_length=32)


class PushTestRequest(BaseModel):
    """Request body for triggering a signed ``push.test`` webhook ping."""

    url: str | None = Field(default=None, max_length=2048)
    subscription_id: str | None = Field(default=None, max_length=128)
    token: str | None = Field(default=None, max_length=512)
    auth_scheme: str | None = Field(default=None, max_length=32)


class EmailPollResponse(BaseModel):
    """Aggregated inbox polling counters returned by ``POST /email/poll``."""

    account_id: str = "all"
    fetched: int = 0
    processed: int = 0
    saved_files: int = 0
    duplicates: int = 0
    discarded: int = 0
    transient_errors: int = 0
    skipped_existing: int = 0
    duration_ms: float = 0.0


class EmailAccountCreateRequest(BaseModel):
    """Request body for dynamically registering an IMAP account via ``POST /email/accounts``."""

    account_id: str | None = Field(default=None, max_length=64)
    email: str = Field(min_length=3, max_length=320)
    username: str | None = Field(default=None, max_length=320)
    password: SecretStr = Field(repr=False)
    host: str | None = Field(default=None, max_length=256)
    port: int | None = Field(default=None, ge=1, le=65535)
    use_ssl: bool | None = None
    starttls: bool | None = None
    allow_insecure: bool | None = None
    folder: str | None = Field(default=None, min_length=1, max_length=128)
    include_spam: bool | None = None
    spam_folder: str | None = Field(default=None, max_length=128)
    poll_interval_seconds: float | None = Field(default=None, gt=0)
    idle_enabled: bool | None = None
    idle_timeout_seconds: float | None = Field(default=None, ge=5.0, le=1500.0)
    batch_limit: int | None = Field(default=None, ge=1, le=2000)
    timeout_seconds: float | None = Field(default=None, gt=0)
    connections: int | None = Field(default=None, ge=1, le=16)
    fetch_criteria: Literal["UNSEEN", "ALL"] | None = None
    mark_seen_on_invoice: bool | None = None
    mark_seen_on_terminal: bool | None = None
    processed_folder: str | None = Field(default=None, max_length=128)
    discarded_folder: str | None = Field(default=None, max_length=128)
    verify_connection: bool = False


class EmailWebhookResponse(BaseModel):
    """Ingestion outcome returned by ``POST /webhooks/email/{provider}``."""

    source_id: str
    status: str
    saved_files: int = 0
    duplicate_checksums: list[str] = Field(default_factory=list)
    discard_reason: str | None = None
