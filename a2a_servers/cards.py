"""Canonical A2A v1.0+ Agent Cards and Authenticated Extended Agent Cards for all 3 agents.

Streaming Policy (ADR-002):
  ``capabilities.streaming = True`` is enabled on ALL 3 Agent Cards:
    * ``lg-invoice-auditor``   (/a2a/v1/orchestrator + root /.well-known/agent-card.json)
    * ``adk-validation-agent`` (/a2a/v1/validation)
    * ``adk-rag-agent``        (/a2a/v1/rag)

Public Card vs Authenticated Extended Card:
  * Public Card contains identity, public URL, capabilities, securitySchemes, and public skills.
  * Authenticated Extended Card (via ``GetExtendedAgentCard`` / ``agent/getAuthenticatedExtendedCard``)
    appends detailed operational limits, skill schemas, and internal MCP dependency metadata.
"""
from __future__ import annotations

from typing import Any

from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

from a2a_servers import A2A_AGENT_VERSION, A2A_PROTOCOL_VERSION
from config.config import get_settings
from config.rules import load_pipeline

AGENT_KEYS = ("orchestrator", "validation", "rag")

AGENT_METADATA: dict[str, dict[str, Any]] = {
    "orchestrator": {
        "id": "lg-invoice-auditor",
        "framework": "langgraph",
        "delegatesTo": ["adk-validation-agent", "adk-rag-agent"],
        "mcpDependencies": ["mcp-document", "mcp-validation", "mcp-rag"],
        "writeBoundary": "sole-audit-writer-and-hitl-owner",
    },
    "validation": {
        "id": "adk-validation-agent",
        "framework": "google-adk",
        "mcpDependencies": ["mcp-validation"],
        "writeBoundary": "read-validate-build-only",
    },
    "rag": {
        "id": "adk-rag-agent",
        "framework": "google-adk",
        "mcpDependencies": ["mcp-rag"],
        "writeBoundary": "read-only-cache-only",
    },
}


def resolve_public_base_url(request_base_url: str | None = None) -> str:
    """Resolve the public origin advertised in Agent Cards (never leaks internal container IPs)."""
    configured = (get_settings().A2A_PUBLIC_BASE_URL or "").strip().rstrip("/")
    if configured:
        return configured
    if request_base_url:
        return request_base_url.strip().rstrip("/")
    return "http://agent:8000"


def _bearer_security() -> tuple[dict[str, SecurityScheme], list[SecurityRequirement]]:
    """Build the shared HTTP Bearer security scheme and requirement definitions for Agent Cards."""
    schemes = {
        "bearerAuth": SecurityScheme(
            http_auth_security_scheme=HTTPAuthSecurityScheme(
                scheme="bearer",
                bearer_format="JWT or HMAC-SHA256 Service Token",
                description="Service-to-service Bearer token verified via HMAC-SHA256 or corporate OIDC JWKS.",
            )
        )
    }
    reqs = [SecurityRequirement(schemes={"bearerAuth": StringList(list=[])})]
    return schemes, reqs


def _agent_url(agent_key: str, base_url: str) -> str:
    """Construct the versioned JSON-RPC endpoint URL for ``agent_key`` under ``base_url``."""
    return f"{base_url.rstrip('/')}/a2a/v1/{agent_key}"


def build_validation_agent_card(
    base_url: str | None = None,
    *,
    extended: bool = False,
) -> AgentCard:
    """Build the A2A ``AgentCard`` for ``adk-validation-agent`` (public or authenticated extended)."""
    base = resolve_public_base_url(base_url)
    url = _agent_url("validation", base)
    push_enabled = bool(get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED)
    schemes, reqs = _bearer_security()

    skills = [
        AgentSkill(
            id="validate_invoice",
            name="Full Invoice Data & ERP Business Validation + Report Synthesis",
            description=(
                "Applies human corrections overlay, executes rules.yaml completeness and arithmetic checks, "
                "cross-verifies line items against mock-erp HTTP APIs, computes tolerance deviations, "
                "and synthesizes recommendation + JSON/HTML audit report artifacts."
            ),
            tags=["invoice", "validation", "erp", "reporting", "google-adk", "mcp-validation"],
            examples=["Validate invoice 3f8a... against ERP PO-2025-104 and build report version 1."],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
        AgentSkill(
            id="check_invoice_completeness",
            name="Invoice Data Completeness & Arithmetic Check",
            description="Validates extracted invoice fields against active audit://config/rules policies without ERP calls.",
            tags=["invoice", "completeness", "rules", "google-adk"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
        AgentSkill(
            id="verify_erp_match",
            name="ERP Purchase Order, Vendor & SKU Cross-Verification",
            description="Verifies invoice header and line items strictly via mock-erp HTTP endpoints and returns structured discrepancy items.",
            tags=["erp", "po-matching", "discrepancies", "google-adk"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
    ]
    desc = (
        "Google ADK specialist agent performing rule-based invoice completeness checks, "
        "HTTP-bounded ERP PO/vendor/SKU cross-validation, semantic anomaly detection, "
        "and audit report synthesis via FastMCP."
    )
    if extended:
        s = get_settings()
        desc += (
            f" [Extended: mcp=mcp-validation; writeBoundary=read-validate-build-only; "
            f"timeout_s={s.A2A_TIMEOUT_VALIDATION_SECONDS}; max_request_bytes={s.A2A_MAX_REQUEST_BYTES}]"
        )

    return AgentCard(
        name="AI Invoice Auditor — ADK Validation Specialist",
        description=desc,
        version=A2A_AGENT_VERSION,
        provider=AgentProvider(
            organization="AI Invoice Auditor Enterprise Platform",
            url=f"{base}/docs",
        ),
        supported_interfaces=[
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version=A2A_PROTOCOL_VERSION,
            ),
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=push_enabled,
            extended_agent_card=True,
        ),
        security_schemes=schemes,
        security_requirements=reqs,
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        skills=skills,
    )


def build_rag_agent_card(
    base_url: str | None = None,
    *,
    extended: bool = False,
) -> AgentCard:
    """Build the A2A ``AgentCard`` for ``adk-rag-agent`` (public or authenticated extended)."""
    base = resolve_public_base_url(base_url)
    url = _agent_url("rag", base)
    push_enabled = bool(get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED)
    schemes, reqs = _bearer_security()

    skills = [
        AgentSkill(
            id="answer_audit_query",
            name="Grounded Invoice Audit Q&A (Hybrid SQL + Vector RAG + Reflection)",
            description=(
                "Answers structured analytics and semantic audit questions with inline [n] citations, "
                "read-only SQL transparency, and RAGAS Triad reflection scores."
            ),
            tags=["rag", "text-to-sql", "qdrant", "ragas", "google-adk", "mcp-rag"],
            examples=[
                "Which invoices from Acme Logistics were rejected due to unit price mismatches?",
                "Why was invoice INV-2025-0042 flagged for manual review?",
            ],
            input_modes=["application/json", "text/plain"],
            output_modes=["application/json", "text/plain"],
        ),
        AgentSkill(
            id="explain_invoice_discrepancies",
            name="Invoice-Scoped Discrepancy Explanation",
            description="Explains discrepancies, translation confidence, and audit history for a specific invoice_id using filtered hybrid retrieval.",
            tags=["invoice", "discrepancies", "explanation", "google-adk"],
            input_modes=["application/json", "text/plain"],
            output_modes=["application/json", "text/plain"],
        ),
    ]
    desc = (
        "Google ADK specialist agent answering natural-language audit questions via Redis two-layer cache, "
        "query routing, guarded read-only Text-to-SQL, hybrid Qdrant RRF retrieval, contextual augmentation, "
        "Bedrock synthesis, and RAGAS Triad reflection (threshold > 0.7, max 3 retries)."
    )
    if extended:
        s = get_settings()
        desc += (
            f" [Extended: mcp=mcp-rag; writeBoundary=read-only-cache-only; "
            f"max_rag_retries=3; timeout_s={s.A2A_TIMEOUT_RAG_SECONDS}]"
        )

    return AgentCard(
        name="AI Invoice Auditor — ADK RAG & Audit Intelligence Specialist",
        description=desc,
        version=A2A_AGENT_VERSION,
        provider=AgentProvider(
            organization="AI Invoice Auditor Enterprise Platform",
            url=f"{base}/docs",
        ),
        supported_interfaces=[
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version=A2A_PROTOCOL_VERSION,
            ),
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=push_enabled,
            extended_agent_card=True,
        ),
        security_schemes=schemes,
        security_requirements=reqs,
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        skills=skills,
    )


def build_orchestrator_agent_card(
    base_url: str | None = None,
    *,
    extended: bool = False,
) -> AgentCard:
    """Build the A2A ``AgentCard`` for ``lg-invoice-auditor`` (public or authenticated extended)."""
    base = resolve_public_base_url(base_url)
    url = _agent_url("orchestrator", base)
    push_enabled = bool(get_settings().A2A_PUSH_NOTIFICATIONS_ENABLED)
    schemes, reqs = _bearer_security()

    skills = [
        AgentSkill(
            id="audit_invoice",
            name="End-to-End Multilingual Invoice Audit (HITL Supported)",
            description=(
                "Processes an invoice file on /data/incoming through ingestion, ADK validation, "
                "report persistence, HITL input-required review pause, and Qdrant indexing."
            ),
            tags=["orchestration", "langgraph", "hitl", "invoice-audit"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
        AgentSkill(
            id="submit_hitl_decision",
            name="Submit Human Auditor Decision & Corrections",
            description="Resumes a paused input-required invoice audit task with approve, reject, or manual_review + immutable field corrections.",
            tags=["hitl", "review", "corrections", "langgraph"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
        AgentSkill(
            id="revalidate_invoice",
            name="Trigger Fresh Invoice Revalidation",
            description="Starts a new validation cycle for a decided or validation_error invoice via ADK Validation Specialist.",
            tags=["revalidation", "langgraph", "a2a"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
        AgentSkill(
            id="ask_audit_assistant",
            name="Audit Assistant Natural-Language Query",
            description="Delegates structured and semantic invoice questions to the ADK RAG Specialist over A2A.",
            tags=["query", "rag", "sql", "a2a"],
            input_modes=["application/json", "text/plain"],
            output_modes=["application/json", "text/plain"],
        ),
        AgentSkill(
            id="poll_email_inboxes",
            name="Poll Concurrently Monitored Email Inboxes for Invoices",
            description=(
                "Invokes the Invoice-Monitor Agent (FastMCP doc.poll_email_inboxes) across one or all "
                "registered email accounts, pushing validated unique invoices into /data/incoming."
            ),
            tags=["email", "imap", "monitor", "ingestion", "langgraph", "mcp-document"],
            input_modes=["application/json"],
            output_modes=["application/json"],
        ),
    ]
    desc = (
        "Primary LangGraph stateful orchestrator coordinating multilingual invoice ingestion, "
        "A2A delegation to Google ADK specialists, durable PostgreSQL Human-in-the-Loop (HITL) "
        "review cycles, Qdrant vector indexing, and audit Q&A."
    )
    if extended:
        s = get_settings()
        try:
            max_cycles = load_pipeline().review.max_review_cycles
        except Exception:  # noqa: BLE001
            max_cycles = 3
        desc += (
            f" [Extended: delegatesTo=adk-validation-agent,adk-rag-agent; "
            f"max_review_cycles={max_cycles}; max_concurrent_tasks={s.A2A_MAX_CONCURRENT_TASKS}]"
        )

    return AgentCard(
        name="AI Invoice Auditor — LangGraph Orchestrator",
        description=desc,
        version=A2A_AGENT_VERSION,
        provider=AgentProvider(
            organization="AI Invoice Auditor Enterprise Platform",
            url=f"{base}/docs",
        ),
        supported_interfaces=[
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version=A2A_PROTOCOL_VERSION,
            ),
            AgentInterface(
                url=url,
                protocol_binding="JSONRPC",
                protocol_version="0.3",
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=push_enabled,
            extended_agent_card=True,
        ),
        security_schemes=schemes,
        security_requirements=reqs,
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        skills=skills,
    )


def build_agent_card(agent_key: str, base_url: str | None = None, *, extended: bool = False) -> AgentCard:
    """Dispatch ``agent_key`` (``orchestrator``, ``validation``, or ``rag``) to its card builder."""
    key = agent_key.strip().lower()
    if key == "orchestrator":
        return build_orchestrator_agent_card(base_url, extended=extended)
    if key == "validation":
        return build_validation_agent_card(base_url, extended=extended)
    if key == "rag":
        return build_rag_agent_card(base_url, extended=extended)
    raise KeyError(f"unknown A2A agent key: {agent_key!r}")


def serialize_agent_card(agent_key: str, base_url: str | None = None, *, extended: bool = False) -> dict[str, Any]:
    """Serialize an AgentCard to A2A v1.0+ JSON with v0.3 interoperability fields.

    Includes both canonical v1.0 ``supportedInterfaces``/``securitySchemes`` AND
    interoperable ``protocolVersion``/``url``/``capabilities.stateTransitionHistory``/``metadata``
    so v1.0 ``a2a-sdk`` clients and legacy v0.2/v0.3 clients both discover cleanly.
    """
    card = build_agent_card(agent_key, base_url, extended=extended)
    out = agent_card_to_dict(card)
    primary_url = card.supported_interfaces[0].url if card.supported_interfaces else ""
    out["protocolVersion"] = A2A_PROTOCOL_VERSION
    out["url"] = primary_url
    caps = dict(out.get("capabilities") or {})
    caps["streaming"] = True
    caps["pushNotifications"] = bool(card.capabilities.push_notifications)
    caps["stateTransitionHistory"] = True
    caps["extendedAgentCard"] = True
    out["capabilities"] = caps
    out["security"] = [{"bearerAuth": []}]
    # Public card exposes safe framework/role metadata only (never internal DB/host details)
    meta = dict(AGENT_METADATA[agent_key])
    if extended:
        s = get_settings()
        try:
            pipe = load_pipeline()
            max_cycles = pipe.review.max_review_cycles
            max_rag_attempts = max(3, pipe.rag.reflection.max_attempts)
        except Exception:  # noqa: BLE001
            max_cycles = 3
            max_rag_attempts = 3
        meta["operationalLimits"] = {
            "maxReviewCycles": max_cycles,
            "maxRagRetries": max_rag_attempts,
            "maxRequestBytes": int(s.A2A_MAX_REQUEST_BYTES),
            "maxConcurrentTasks": int(s.A2A_MAX_CONCURRENT_TASKS),
            "timeoutTiersSeconds": {
                "discovery": float(s.A2A_TIMEOUT_DISCOVERY_SECONDS),
                "validation": float(s.A2A_TIMEOUT_VALIDATION_SECONDS),
                "rag": float(s.A2A_TIMEOUT_RAG_SECONDS),
                "streamHeartbeat": float(s.A2A_STREAM_HEARTBEAT_SECONDS),
            },
        }
    else:
        # Strip internal operational limits from public discovery card
        meta.pop("operationalLimits", None)
    out["metadata"] = meta
    return out
