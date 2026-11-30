"""API request/response models. HumanDecision (domain) is reused as the
decision request body, so the API and the graph validate identically."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str
    dependencies: dict[str, bool] = Field(default_factory=dict)
    monitor_alive: bool | None = None


class RunResult(BaseModel):
    invoice_id: str | None
    thread_id: str
    status: str | None
    awaiting_review: bool
    review: dict[str, Any] | None = None
    final_decision: str | None = None
    index_status: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class RevalidateRequest(BaseModel):
    requested_by: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(None, max_length=2000)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    invoice_id: str | None = Field(None, pattern=r"^[0-9a-fA-F-]{36}$")
    vendor: str | None = Field(None, max_length=200)
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)


class QueryResponse(BaseModel):
    answer: str | None
    route: str | None
    answer_source: str | None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    sql: str | None = None
    reflection_scores: dict[str, float] = Field(default_factory=dict)
    low_confidence: bool = False
    failed: bool = False


class ReindexRequest(BaseModel):
    invoice_id: str | None = Field(None, description="omit to rebuild the whole index from Postgres")


class ScanResponse(BaseModel):
    submitted: int
