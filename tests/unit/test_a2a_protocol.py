"""Unit tests for A2A Protocol v1.0+ Discovery, Agent Cards, Schemas, Auth/RBAC,
Payload/Rate Guards, SSRF-Hardened Push Notifications, and Typed Error Mapping
(see docs/features/a2a_protocol.md).

Grouped log output: tests/unit/test_a2a_protocol.log
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import httpx
import jwt
import pytest
from a2a.types import AgentCard
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.protobuf import json_format
from pydantic import ValidationError

from a2a_servers.cards import serialize_agent_card
from a2a_servers.common.auth import (
    A2AAuthError,
    A2AScopeError,
    authorize_skill,
    mint_service_token,
    verify_bearer_token,
)
from a2a_servers.common.errors import (
    A2ABackpressureError,
    A2APayloadTooLargeError,
    A2ATransportError,
    map_exception_to_a2a_error,
    raise_from_a2a_error,
)
from a2a_servers.common.push import (
    UnsafePushUrlError,
    sign_webhook_payload,
    validate_push_url,
    verify_webhook_signature,
)
from a2a_servers.common.schemas import (
    AuditInvoiceTaskInput,
    AuditQueryTaskInput,
    ValidateInvoiceTaskInput,
    extract_part_data,
    make_data_part,
)
from config.config import get_settings
from core_agents.rag_agents.sql_tool import UnsafeSQLError
from integrations.erp_client import ErpUnavailableError
from mcp_servers.common.schemas import ToolValidationError
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_a2a_protocol")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture A2A protocol, auth, and push test logs into the module log file."""
    with capture_logs_to(
        __file__,
        logger_names=("test_a2a_protocol", "a2a.audit", "a2a.auth", "a2a.push"),
    ) as path:
        log.info("=== START: A2A Protocol, Security, Auth/RBAC, Push SSRF & Schema Unit Tests ===")
        yield path
        log.info("=== END: A2A Protocol, Security, Auth/RBAC, Push SSRF & Schema Unit Tests ===")


# ------------------------------------------------------------------ 1. Discovery & Cards
def test_agent_cards_v1_and_legacy_discovery_zero_redirects(mcp_http_server: str):
    """Verify canonical and legacy Agent Card discovery, ETag/304, registry, and 404s.

    Fetches root and per-agent `/.well-known/agent-card.json` and `/.well-known/agent.json`
    with `follow_redirects=False`, validates capabilities, skills, protobuf `AgentCard`
    parsing, `If-None-Match` 304 responses, `/a2a/v1/agents`, and unknown-agent 404.
    """
    log.info("--- [1/7] Canonical /.well-known/agent-card.json + legacy /.well-known/agent.json + /a2a/v1/agents ---")
    base = mcp_http_server

    # Root canonical & legacy alias return identical card with 200 OK & ETag/304 support
    r_canon = httpx.get(f"{base}/.well-known/agent-card.json", follow_redirects=False, timeout=5.0)
    r_legacy = httpx.get(f"{base}/.well-known/agent.json", follow_redirects=False, timeout=5.0)
    assert r_canon.status_code == 200 and r_legacy.status_code == 200
    assert r_canon.json() == r_legacy.json()
    assert "etag" in {k.lower() for k in r_canon.headers}

    r_304 = httpx.get(
        f"{base}/.well-known/agent-card.json",
        headers={"If-None-Match": r_canon.headers["ETag"]},
        follow_redirects=False,
        timeout=5.0,
    )
    assert r_304.status_code == 304

    # All 3 per-agent cards (both canonical & legacy paths) + streaming=True + valid A2A v1.0 proto
    for key, expected_fw, expected_skills in (
        (
            "orchestrator",
            "langgraph",
            {
                "audit_invoice",
                "submit_hitl_decision",
                "revalidate_invoice",
                "ask_audit_assistant",
                "poll_email_inboxes",
            },
        ),
        ("validation", "google-adk", {"validate_invoice", "check_invoice_completeness", "verify_erp_match"}),
        ("rag", "google-adk", {"answer_audit_query", "explain_invoice_discrepancies"}),
    ):
        rc = httpx.get(f"{base}/a2a/v1/{key}/.well-known/agent-card.json", follow_redirects=False, timeout=5.0)
        rl = httpx.get(f"{base}/a2a/v1/{key}/.well-known/agent.json", follow_redirects=False, timeout=5.0)
        assert rc.status_code == 200 and rl.status_code == 200
        card = rc.json()
        assert card == rl.json()
        assert card["protocolVersion"] == "1.0"
        assert card["capabilities"]["streaming"] is True
        assert card["capabilities"]["pushNotifications"] is True
        assert card["capabilities"]["stateTransitionHistory"] is True
        assert card["capabilities"]["extendedAgentCard"] is True
        assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
        assert card["supportedInterfaces"][0]["protocolVersion"] == "1.0"
        assert "bearerAuth" in card["securitySchemes"]
        assert card["metadata"]["framework"] == expected_fw
        assert {s["id"] for s in card["skills"]} == expected_skills
        # Verify official a2a-sdk protobuf AgentCard parses it cleanly
        pb_card = AgentCard()
        json_format.ParseDict(card, pb_card, ignore_unknown_fields=True)
        assert pb_card.capabilities.streaming is True

    # Registry endpoint lists all 3 active agents (both without and with trailing slash, zero redirects)
    r_reg = httpx.get(f"{base}/a2a/v1/agents", follow_redirects=False, timeout=5.0)
    r_reg_slash = httpx.get(f"{base}/a2a/v1/agents/", follow_redirects=False, timeout=5.0)
    assert r_reg.status_code == 200 and r_reg_slash.status_code == 200
    reg = r_reg.json()
    assert reg == r_reg_slash.json()
    assert reg["protocolVersion"] == "1.0"
    assert {a["id"] for a in reg["agents"]} == {"lg-invoice-auditor", "adk-validation-agent", "adk-rag-agent"}

    # Unknown agent returns 404 (never 307)
    r_404 = httpx.get(f"{base}/a2a/v1/nonexistent/.well-known/agent-card.json", follow_redirects=False, timeout=5.0)
    assert r_404.status_code == 404
    log.info("PASS [1/7]: All canonical & legacy Agent Cards, ETag/304, registry, and zero-redirect routing verified")


# ------------------------------------------------------------------ 2. Extended Cards
def test_authenticated_extended_agent_cards_v1_and_v03(mcp_http_server: str):
    """Verify authenticated Extended Agent Card RPCs across A2A v1.0 and v0.3 aliases.

    Mints HMAC tokens for all three agents, invokes `GetExtendedAgentCard` and legacy
    `agent/getAuthenticatedExtendedCard` (with trailing slash and no redirects), and checks
    that `operationalLimits` appears only in extended card serialization.
    """
    log.info("--- [2/7] Authenticated Extended Agent Card (v1.0 GetExtendedAgentCard & v0.3 alias) ---")
    base = mcp_http_server
    for key, aud in (
        ("orchestrator", "lg-invoice-auditor"),
        ("validation", "adk-validation-agent"),
        ("rag", "adk-rag-agent"),
    ):
        tok = mint_service_token(subject="langgraph_orchestrator", audience=aud)

        # v1.0 GetExtendedAgentCard
        r1 = httpx.post(
            f"{base}/a2a/v1/{key}",
            json={"jsonrpc": "2.0", "id": "ext-v1", "method": "GetExtendedAgentCard", "params": {}},
            headers={"Authorization": f"Bearer {tok}", "A2A-Version": "1.0"},
            follow_redirects=False,
            timeout=5.0,
        )
        assert r1.status_code == 200, r1.text
        res1 = r1.json()["result"]
        assert "[Extended:" in res1["description"]

        # v0.3 agent/getAuthenticatedExtendedCard (with trailing slash — zero 307 redirect!)
        r2 = httpx.post(
            f"{base}/a2a/v1/{key}/",
            json={"jsonrpc": "2.0", "id": "ext-v03", "method": "agent/getAuthenticatedExtendedCard", "params": {}},
            headers={"Authorization": f"Bearer {tok}"},
            follow_redirects=False,
            timeout=5.0,
        )
        assert r2.status_code == 200, r2.text
        res2 = r2.json()["result"]
        assert "[Extended:" in res2["description"]

    # Public card never exposes internal operationalLimits while extended serializer does
    pub = serialize_agent_card("orchestrator", extended=False)
    ext = serialize_agent_card("orchestrator", extended=True)
    assert "operationalLimits" not in pub["metadata"]
    assert ext["metadata"]["operationalLimits"]["maxReviewCycles"] == 3
    log.info("PASS [2/7]: Authenticated Extended Cards verified across both A2A v1.0 and v0.3")


# ------------------------------------------------------------------ 3. Auth (HMAC + JWT + none) & RBAC
def test_bearer_auth_hmac_jwt_and_skill_rbac(monkeypatch: pytest.MonkeyPatch, mcp_http_server: str):
    """Verify HMAC, RS256 JWT, and `none` auth modes plus HTTP 401/403 skill RBAC.

    Tests valid/expired/wrong-audience/missing HMAC tokens, subject skill allowlists and
    denials (`A2AScopeError`), ASGI middleware 401/403 responses, asymmetric RS256 JWT
    verification with narrow token scopes, and local `none` auth override mode.
    """
    log.info("--- [3/7] HMAC & RS256 JWT Bearer auth, expired/invalid rejection (401), and skill RBAC (403) ---")
    s = get_settings()
    base = mcp_http_server

    # A. HMAC valid, expired, wrong audience, missing header
    tok = mint_service_token(subject="langgraph_orchestrator", audience="adk-validation-agent", ttl_seconds=60)
    ident = verify_bearer_token(f"Bearer {tok}", expected_agent="validation")
    assert ident.subject == "langgraph_orchestrator" and ident.auth_mode == "hmac"
    authorize_skill(ident, "validation", "validate_invoice")

    with pytest.raises(A2AAuthError):
        verify_bearer_token(None, expected_agent="validation")
    with pytest.raises(A2AAuthError):
        verify_bearer_token("Basic abc123", expected_agent="validation")
    with pytest.raises(A2AAuthError):
        verify_bearer_token(f"Bearer {tok}", expected_agent="rag")  # audience mismatch

    expired_tok = jwt.encode(
        {
            "iss": s.A2A_JWT_ISSUER,
            "sub": "langgraph_orchestrator",
            "aud": "adk-validation-agent",
            "iat": int(time.time()) - 120,
            "exp": int(time.time()) - 60,
        },
        "wrong-or-expired",
        algorithm="HS256",
    )
    with pytest.raises(A2AAuthError):
        verify_bearer_token(f"Bearer {expired_tok}", expected_agent="validation")

    # B. Skill-level RBAC enforcement
    ui_tok = mint_service_token(subject="streamlit_ui", audience="lg-invoice-auditor")
    ui_ident = verify_bearer_token(f"Bearer {ui_tok}", expected_agent="orchestrator")
    authorize_skill(ui_ident, "orchestrator", "ask_audit_assistant")
    authorize_skill(ui_ident, "orchestrator", "submit_hitl_decision")
    with pytest.raises(A2AScopeError):
        authorize_skill(ui_ident, "orchestrator", "audit_invoice")

    ro_tok = mint_service_token(subject="readonly_client", audience="adk-validation-agent")
    ro_ident = verify_bearer_token(f"Bearer {ro_tok}", expected_agent="validation")
    authorize_skill(ro_ident, "validation", "check_invoice_completeness")
    with pytest.raises(A2AScopeError):
        authorize_skill(ro_ident, "validation", "validate_invoice")

    # HTTP-level 401 and 403 enforcement via A2A ASGI middleware
    r_401 = httpx.post(
        f"{base}/a2a/v1/orchestrator",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": {}},
        follow_redirects=False,
    )
    assert r_401.status_code == 401 and r_401.json()["error"]["data"]["code"] == "UNAUTHORIZED"

    r_403 = httpx.post(
        f"{base}/a2a/v1/orchestrator",
        json={
            "jsonrpc": "2.0",
            "id": "2",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-403",
                    "role": "ROLE_USER",
                    "parts": [{"data": {"skill": "audit_invoice", "file_path": "/data/incoming/a.pdf"}}],
                }
            },
        },
        headers={"Authorization": f"Bearer {ui_tok}", "A2A-Version": "1.0"},
        follow_redirects=False,
    )
    assert r_403.status_code == 403 and r_403.json()["error"]["data"]["code"] == "FORBIDDEN"

    # C. Asymmetric RS256 JWT verification mode
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_pem = (
        priv_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    priv_pem = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    monkeypatch.setattr(s, "A2A_AUTH_MODE", "jwt")
    monkeypatch.setattr(s, "A2A_JWT_PUBLIC_KEY", pub_pem)
    rs_tok = jwt.encode(
        {
            "iss": s.A2A_JWT_ISSUER,
            "sub": "external_auditor",
            "aud": "adk-rag-agent",
            "iat": int(time.time()),
            "exp": int(time.time()) + 120,
            "scope": "answer_audit_query",
        },
        priv_pem,
        algorithm="RS256",
    )
    rs_ident = verify_bearer_token(f"Bearer {rs_tok}", expected_agent="rag")
    assert rs_ident.subject == "external_auditor" and rs_ident.auth_mode == "jwt"
    authorize_skill(rs_ident, "rag", "answer_audit_query")
    with pytest.raises(A2AScopeError):
        authorize_skill(rs_ident, "rag", "explain_invoice_discrepancies")  # outside narrow token scope

    # D. Local test override mode 'none'
    monkeypatch.setattr(s, "A2A_AUTH_MODE", "none")
    none_ident = verify_bearer_token(None, expected_agent="rag")
    assert none_ident.auth_mode == "none"
    log.info("PASS [3/7]: HMAC, RS256 JWT, none override, HTTP 401/403, and skill RBAC all verified")


# ------------------------------------------------------------------ 4. Payload size cap
def test_payload_size_limit_returns_413(monkeypatch: pytest.MonkeyPatch, mcp_http_server: str):
    """Verify A2A middleware rejects request bodies exceeding `A2A_MAX_REQUEST_BYTES`.

    Lowers the configured byte limit to 2048, posts a >3000-byte JSON-RPC payload to
    `/a2a/v1/rag`, and asserts HTTP 413 with JSON-RPC error code `PAYLOAD_TOO_LARGE`.
    """
    log.info("--- [4/7] EnterpriseA2AMiddleware rejects oversized payloads with HTTP 413 ---")
    s = get_settings()
    monkeypatch.setattr(s, "A2A_MAX_REQUEST_BYTES", 2048)
    tok = mint_service_token(subject="langgraph_orchestrator", audience="adk-rag-agent")
    r = httpx.post(
        f"{mcp_http_server}/a2a/v1/rag",
        content=(b'{"jsonrpc":"2.0","id":"big","method":"SendMessage","params":{"pad":"' + b"A" * 3000 + b'"}}'),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "A2A-Version": "1.0"},
        follow_redirects=False,
    )
    assert r.status_code == 413
    assert r.json()["error"]["data"]["code"] == "PAYLOAD_TOO_LARGE"
    log.info("PASS [4/7]: Payload size cap (413 PAYLOAD_TOO_LARGE) verified")


# ------------------------------------------------------------------ 5. Schemas & Path Confinement
def test_strict_pydantic_schemas_binary_guard_and_path_confinement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify strict A2A input DTOs, binary payload bans, path confinement, and Part encoding.

    Tests `extra='forbid'` rejection on `AuditQueryTaskInput`, binary key and base64 data
    URI rejection on `ValidateInvoiceTaskInput`, `INCOMING_DIR` confinement on
    `AuditInvoiceTaskInput`, and integer preservation across `make_data_part`/`extract_part_data`.
    """
    log.info("--- [5/7] Strict Pydantic v2 DTOs (extra=forbid, binary/base64 ban, INCOMING_DIR confinement) ---")
    s = get_settings()
    inc = tmp_path / "incoming"
    inc.mkdir()
    monkeypatch.setattr(s, "INCOMING_DIR", inc)
    good_pdf = inc / "inv1.pdf"
    good_pdf.write_bytes(b"%PDF-1.4")

    # extra='forbid' rejects unexpected fields
    with pytest.raises(ValidationError):
        AuditQueryTaskInput(question="hi", unexpected_field="nope")  # type: ignore[call-arg]

    # Binary/base64 rejection on ValidateInvoiceTaskInput
    with pytest.raises(ValidationError, match="binary payload key"):
        ValidateInvoiceTaskInput(invoice_id="i1", extracted={"file_bytes": "AAA"})
    with pytest.raises(ValidationError, match="base64 data URIs"):
        ValidateInvoiceTaskInput(invoice_id="i1", extracted={"raw": "data:application/pdf;base64,JVBERi0="})

    # Path confinement on AuditInvoiceTaskInput
    ok = AuditInvoiceTaskInput(file_path=str(good_pdf))
    assert ok.resolved_confined_path() == good_pdf.resolve()
    bad = AuditInvoiceTaskInput(file_path="/etc/passwd")
    with pytest.raises(ToolValidationError):
        bad.resolved_confined_path()

    # Protobuf Part round-trip preserves whole integers cleanly
    part = make_data_part({"version": 2, "score": 0.85, "items": [{"line_no": 1}]})
    decoded = extract_part_data(part)
    assert decoded == {"version": 2, "score": 0.85, "items": [{"line_no": 1}]}
    assert isinstance(decoded["version"], int) and isinstance(decoded["items"][0]["line_no"], int)
    log.info("PASS [5/7]: Strict schemas, binary ban, path confinement, and Part round-trip verified")


# ------------------------------------------------------------------ 6. SSRF-Hardened Push Notifications
def test_ssrf_push_url_guard_and_hmac_webhook_signature(monkeypatch: pytest.MonkeyPatch):
    """Verify SSRF push URL filtering, allowlist behavior, and HMAC-SHA256 webhook signatures.

    Asserts `validate_push_url` rejects IMDS, loopback, private, insecure HTTP, FTP, and
    credentialed URLs, allows explicitly allowlisted loopback while still blocking cloud
    metadata, and verifies signature validation plus wrong-secret and replay-skew rejection.
    """
    log.info(
        "--- [6/7] SSRF push guard (blocks 169.254.169.254, loopback, private, http) & HMAC webhook signatures ---"
    )
    s = get_settings()
    monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "")

    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/hook",
        "https://127.0.0.1/hook",
        "https://[::1]/hook",
        "https://10.0.0.5/hook",
        "https://192.168.1.10/hook",
        "http://example.com/hook",
        "ftp://example.com/hook",
        "https://user:pass@example.com/hook",
    ):
        with pytest.raises(UnsafePushUrlError):
            validate_push_url(bad_url)

    # Explicit allowlist enables internal test host while STILL blocking cloud metadata!
    monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "127.0.0.1,169.254.169.254")
    assert validate_push_url("http://127.0.0.1:9000/hook") == "http://127.0.0.1:9000/hook"
    with pytest.raises(UnsafePushUrlError, match="metadata"):
        validate_push_url("http://169.254.169.254/latest/meta-data/")

    # HMAC-SHA256 webhook signature signing + verification + replay skew rejection
    body = b'{"taskId":"t-1","state":"input_required"}'
    ts = 1750000000
    sig = sign_webhook_payload(body, timestamp=ts, secret="webhook-secret")
    assert sig.startswith("sha256=")
    assert verify_webhook_signature(body, timestamp=ts, signature_header=sig, secret="webhook-secret", now=ts + 10)
    assert not verify_webhook_signature(body, timestamp=ts, signature_header=sig, secret="wrong-secret", now=ts + 10)
    assert not verify_webhook_signature(body, timestamp=ts, signature_header=sig, secret="webhook-secret", now=ts + 999)
    log.info("PASS [6/7]: SSRF push URL blocklist and HMAC-SHA256 webhook signatures verified")


# ------------------------------------------------------------------ 7. Secret-Free Error Mapping
def test_typed_error_mapping_and_secret_redaction():
    """Verify exception-to-A2A error mapping, secret scrubbing, and client reconstruction.

    Checks JSON-RPC codes for `ErpUnavailableError` and `UnsafeSQLError`, confirms DSN
    passwords, AWS keys, and bearer JWTs are stripped from error messages, and asserts
    `raise_from_a2a_error` re-raises the matching typed exception for each error code.
    """
    log.info("--- [7/7] Typed A2A JSON-RPC error codes and secret-free serialization ---")
    e_erp = map_exception_to_a2a_error(ErpUnavailableError("mock-erp down"))
    assert e_erp["jsonrpc_code"] == -32053 and e_erp["code"] == "ERP_UNAVAILABLE" and e_erp["retryable"] is False

    e_sql = map_exception_to_a2a_error(UnsafeSQLError("DROP TABLE forbidden"))
    assert e_sql["jsonrpc_code"] == -32040 and e_sql["code"] == "UNSAFE_SQL"

    e_secret = map_exception_to_a2a_error(
        RuntimeError(
            "postgresql://agent_app:SuperSecret99@postgres:5432/db AKIAIOSFODNN7EXAMPLE Bearer eyJhbGciOi.abc.def"
        )
    )
    assert "SuperSecret99" not in e_secret["message"]
    assert "AKIAIOSFODNN7EXAMPLE" not in e_secret["message"]
    assert "eyJhbGciOi" not in e_secret["message"]

    with pytest.raises(ErpUnavailableError):
        raise_from_a2a_error("ERP_UNAVAILABLE", "erp unreachable")
    with pytest.raises(UnsafeSQLError):
        raise_from_a2a_error("UNSAFE_SQL", "unsafe")
    with pytest.raises(A2AAuthError):
        raise_from_a2a_error("UNAUTHORIZED", "bad token")
    with pytest.raises(A2AScopeError):
        raise_from_a2a_error("FORBIDDEN", "denied")
    with pytest.raises(A2APayloadTooLargeError):
        raise_from_a2a_error("PAYLOAD_TOO_LARGE", "too big")
    with pytest.raises(A2ABackpressureError):
        raise_from_a2a_error("RATE_LIMITED", "busy")
    with pytest.raises(A2ATransportError):
        raise_from_a2a_error("AGENT_UNAVAILABLE", "503")
    log.info("PASS [7/7]: Typed A2A error mapping, secret redaction, and client error reconstruction verified")


# ------------------------------------------------------------------ 8. Standard A2A Primitives
def test_session_id_context_id_reference_tasks_list_tasks_and_push_crud(
    monkeypatch: pytest.MonkeyPatch,
    mcp_http_server: str,
):
    """Verify A2A session/context normalization, task listing, extended cards, and push CRUD.

    Sends a legacy `sessionId` request with `referenceTaskIds`, asserts normalization to
    `contextId` and `x-session-id` header echo, exercises `get_task`, `list_tasks`,
    `get_extended_agent_card`, and `send_message` options, then runs full push config CRUD
    on both validation and RAG agents.
    """
    log.info(
        "--- [8/8] Standard A2A primitives: sessionId<->contextId, referenceTaskIds, historyLength, ListTasks, Push CRUD ---"
    )
    from integrations import a2a_client

    base = mcp_http_server
    s = get_settings()
    monkeypatch.setattr(s, "A2A_RAG_URL", f"{base}/a2a/v1/rag")
    monkeypatch.setattr(s, "A2A_VALIDATION_URL", f"{base}/a2a/v1/validation")
    monkeypatch.setattr(s, "A2A_ORCHESTRATOR_URL", f"{base}/a2a/v1/orchestrator")
    monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "127.0.0.1")

    # 1. Legacy sessionId in params.sessionId + referenceTaskIds + messageId -> normalized cleanly to contextId
    tok = mint_service_token(subject="langgraph_orchestrator", audience="adk-rag-agent")
    sess_id = "sess-interop-999"
    r_legacy = httpx.post(
        f"{base}/a2a/v1/rag",
        json={
            "jsonrpc": "2.0",
            "id": "sid-1",
            "method": "SendMessage",
            "params": {
                "sessionId": sess_id,
                "message": {
                    "messageId": "msg-custom-001",
                    "role": "ROLE_USER",
                    "referenceTaskIds": ["prev-task-1", "prev-task-2"],
                    "parts": [{"data": {"skill": "answer_audit_query", "question": "hello"}}],
                },
            },
        },
        headers={"Authorization": f"Bearer {tok}", "A2A-Version": "1.0"},
        follow_redirects=False,
        timeout=15.0,
    )
    assert r_legacy.status_code == 200, r_legacy.text
    assert r_legacy.headers.get("x-session-id") == sess_id
    task_obj = r_legacy.json()["result"]["task"]
    task_id = task_obj["id"]
    assert task_obj["contextId"] == sess_id
    assert task_obj["metadata"]["session_id"] == sess_id
    assert task_obj["metadata"]["reference_task_ids"] == ["prev-task-1", "prev-task-2"]

    # 2. Client get_task(history_length=1) + list_tasks(session_id=...) + get_extended_agent_card
    fetched = a2a_client.get_task("rag", task_id, history_length=1)
    assert fetched["id"] == task_id
    assert fetched["contextId"] == sess_id
    assert len(fetched.get("history") or []) <= 1

    listed = a2a_client.list_tasks("rag", session_id=sess_id, page_size=10)
    listed_ids = [t["id"] for t in (listed.get("tasks") or [])]
    assert task_id in listed_ids

    ext_card = a2a_client.get_extended_agent_card("rag")
    assert "[Extended:" in ext_card["description"]

    # 3. Client send_message with session_id, reference_task_ids, history_length, accepted_output_modes
    ans = a2a_client.send_message(
        "rag",
        "answer_audit_query",
        {"skill": "answer_audit_query", "question": "hi"},
        session_id="sess-client-abc",
        message_id="msg-client-002",
        reference_task_ids=[task_id],
        history_length=2,
        accepted_output_modes=["application/json", "text/plain"],
    )
    assert "answer" in ans
    listed2 = a2a_client.list_tasks("rag", session_id="sess-client-abc")
    assert len(listed2.get("tasks") or []) >= 1
    assert listed2["tasks"][0]["metadata"]["reference_task_ids"] == [task_id]

    # 4. Push Notification Config CRUD on validation & rag agents (enabled by default!)
    v_tok = mint_service_token(subject="langgraph_orchestrator", audience="adk-validation-agent")
    v_resp = httpx.post(
        f"{base}/a2a/v1/validation",
        json={
            "jsonrpc": "2.0",
            "id": "v-push-1",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "msg-val-1",
                    "role": "ROLE_USER",
                    "contextId": "ctx-push-1",
                    "parts": [
                        {
                            "data": {
                                "skill": "check_invoice_completeness",
                                "effective": {
                                    "header": {
                                        "invoice_number": "INV-1",
                                        "vendor_name": "Acme Corp",
                                        "invoice_date": "2025-01-15",
                                        "currency": "USD",
                                        "subtotal": "100.00",
                                        "tax_amount": "0.00",
                                        "total_amount": "100.00",
                                    },
                                    "line_items": [],
                                },
                            }
                        }
                    ],
                }
            },
        },
        headers={"Authorization": f"Bearer {v_tok}", "A2A-Version": "1.0"},
        follow_redirects=False,
        timeout=15.0,
    )
    assert v_resp.status_code == 200, v_resp.text
    v_task_id = v_resp.json()["result"]["task"]["id"]

    created = a2a_client.set_push_notification_config(
        "validation", v_task_id, "http://127.0.0.1:9999/hook", config_id="cfg-1", token="tok-123"
    )
    assert created["taskId"] == v_task_id and created["id"] == "cfg-1"

    got = a2a_client.get_push_notification_config("validation", v_task_id, "cfg-1")
    assert got["url"] == "http://127.0.0.1:9999/hook"

    cfgs = a2a_client.list_push_notification_configs("validation", v_task_id)
    assert any(c["id"] == "cfg-1" for c in (cfgs.get("configs") or []))

    a2a_client.delete_push_notification_config("validation", v_task_id, "cfg-1")
    cfgs_after = a2a_client.list_push_notification_configs("validation", v_task_id)
    assert not any(c["id"] == "cfg-1" for c in (cfgs_after.get("configs") or []))

    # RAG agent also supports Push Notification Config CRUD by default
    rag_push = a2a_client.set_push_notification_config(
        "rag", task_id, "http://127.0.0.1:9999/rag-hook", config_id="rag-cfg-1"
    )
    assert rag_push["taskId"] == task_id and rag_push["id"] == "rag-cfg-1"
    a2a_client.delete_push_notification_config("rag", task_id, "rag-cfg-1")
    log.info(
        "PASS [8/9]: sessionId<->contextId, referenceTaskIds, historyLength, ListTasks, ExtendedCard & Push CRUD verified"
    )


# ------------------------------------------------------------------ 9. Full Push Notification Setup & Security Controls
def test_full_push_notification_setup_inline_lifecycle_and_rest_api(
    monkeypatch: pytest.MonkeyPatch,
    mcp_http_server: str,
):
    """Verify end-to-end push webhook security, REST management APIs, inline, and lifecycle delivery.

    Starts a local HTTP receiver and mounts `api_router` to verify: SSRF/CGNAT/port/CRLF/
    auth-scheme checks, 401/403 RBAC on management endpoints, subscription quota caps,
    signed test pings without reflecting remote response bodies, secret redaction in
    lifecycle events, inline task pushes, per-host rate limiting, delivery audit logs, and
    subscription deletion.
    """
    log.info(
        "--- [9/9] Full Push Notifications & Security: Auth/RBAC, SSRF/CGNAT/Port, CRLF, Redaction, Rate Limit, Quota, Inline & Lifecycle ---"
    )
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from a2a_servers.common.auth import _get_hmac_secret
    from a2a_servers.common.push import (
        PUSH_HOST_GUARD,
        dispatch_invoice_lifecycle_event,
        validate_push_auth_scheme,
        validate_push_header_value,
    )
    from a2a_servers.common.task_store import PUSH_DELIVERY_STORE, PUSH_SUBSCRIPTION_STORE
    from api.routes.routes import router as api_router
    from integrations import a2a_client

    received: list[tuple[dict[str, str], bytes]] = []

    class _Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(ln)
            received.append(({k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"INTERNAL_SECRET_BODY_MUST_NOT_BE_REFLECTED")

        def log_message(self, format, *args):
            return

    httpd = HTTPServer(("127.0.0.1", 0), _Receiver)
    port = httpd.server_address[1]
    t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
    t_srv.start()

    rest_app = FastAPI()
    rest_app.include_router(api_router)
    rest_client = TestClient(rest_app)

    base = mcp_http_server
    s = get_settings()
    monkeypatch.setattr(s, "A2A_RAG_URL", f"{base}/a2a/v1/rag")
    monkeypatch.setattr(s, "A2A_PUSH_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "")
    PUSH_SUBSCRIPTION_STORE.clear_memory()
    PUSH_DELIVERY_STORE.clear_memory()
    PUSH_HOST_GUARD.reset()

    admin_tok = mint_service_token(subject="langgraph_orchestrator", audience="lg-invoice-auditor")
    ro_tok = mint_service_token(subject="readonly_client", audience="lg-invoice-auditor")
    admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
    ro_hdr = {"Authorization": f"Bearer {ro_tok}"}

    try:
        # 1. Extended SSRF unit checks: CGNAT, 0.0.0.0, dangerous infra ports, CRLF & auth_scheme
        for bad_url in (
            "https://100.64.0.1/hook",
            "https://0.0.0.0/hook",
            "https://1.1.1.1:5432/hook",
            "https://1.1.1.1:6379/hook",
            "https://1.1.1.1:11434/hook",
        ):
            with pytest.raises(UnsafePushUrlError):
                validate_push_url(bad_url)
        with pytest.raises(UnsafePushUrlError):
            validate_push_header_value("tok\r\nX-Injected: evil", field_name="token")
        with pytest.raises(UnsafePushUrlError):
            validate_push_auth_scheme("Digest")
        assert validate_push_auth_scheme("bearer") == "Bearer"

        # 2. Public read-only /a2a/push/events catalog works; management routes enforce 401/403!
        r_ev = rest_client.get("/a2a/push/events")
        assert r_ev.status_code == 200
        ev_data = r_ev.json()
        assert ev_data["enabled"] is True
        assert "invoice.awaiting_review" in ev_data["events"]
        assert "a2a.task_update" in ev_data["events"]

        assert rest_client.get("/a2a/push/subscriptions").status_code == 401
        assert rest_client.get("/a2a/push/deliveries").status_code == 401
        assert rest_client.post("/a2a/push/subscriptions", json={"url": "https://example.com/hook"}).status_code == 401
        assert rest_client.post("/a2a/push/test", json={"url": "https://example.com/hook"}).status_code == 401

        # Read-only caller can list (200) but cannot mutate or send test pings (403)
        assert rest_client.get("/a2a/push/subscriptions", headers=ro_hdr).status_code == 200
        assert (
            rest_client.post(
                "/a2a/push/subscriptions", headers=ro_hdr, json={"url": "https://example.com/hook"}
            ).status_code
            == 403
        )
        assert (
            rest_client.post("/a2a/push/test", headers=ro_hdr, json={"url": "https://example.com/hook"}).status_code
            == 403
        )

        # 3. Allowlist 127.0.0.1 for local test receiver; metadata/CRLF/bad-scheme still rejected (400)!
        monkeypatch.setattr(s, "A2A_PUSH_ALLOWED_HOSTS", "127.0.0.1")
        hook_url = f"http://127.0.0.1:{port}/webhook"

        assert (
            rest_client.post(
                "/a2a/push/subscriptions",
                headers=admin_hdr,
                json={"name": "evil", "url": "http://169.254.169.254/latest/meta-data/", "events": ["*"]},
            ).status_code
            == 400
        )
        assert (
            rest_client.post(
                "/a2a/push/subscriptions",
                headers=admin_hdr,
                json={"name": "crlf", "url": hook_url, "token": "bad\r\ntok", "events": ["*"]},
            ).status_code
            == 400
        )
        assert (
            rest_client.post(
                "/a2a/push/subscriptions",
                headers=admin_hdr,
                json={"name": "bad-scheme", "url": hook_url, "auth_scheme": "NTLM", "events": ["*"]},
            ).status_code
            == 400
        )

        # 4. Create valid subscription (201) + enforce subscription quota cap (429)
        monkeypatch.setattr(s, "A2A_PUSH_MAX_SUBSCRIPTIONS", 1)
        r_sub = rest_client.post(
            "/a2a/push/subscriptions",
            headers=admin_hdr,
            json={
                "name": "Finance Alerts",
                "url": hook_url,
                "events": ["invoice.awaiting_review", "invoice.approved", "a2a.task_update"],
                "token": "verify-tok-xyz",
                "auth_scheme": "Bearer",
            },
        )
        assert r_sub.status_code == 201, r_sub.text
        sub = r_sub.json()
        sub_id = sub["subscription_id"]
        assert sub["has_token"] is True and "verify-tok-xyz" not in r_sub.text

        assert (
            rest_client.post(
                "/a2a/push/subscriptions",
                headers=admin_hdr,
                json={"name": "second", "url": hook_url, "events": ["*"]},
            ).status_code
            == 429
        )
        monkeypatch.setattr(s, "A2A_PUSH_MAX_SUBSCRIPTIONS", 50)

        # 5. REST /a2a/push/test delivers signed ping & NEVER reflects remote response body
        r_ping = rest_client.post("/a2a/push/test", headers=admin_hdr, json={"subscription_id": sub_id})
        assert r_ping.status_code == 200, r_ping.text
        ping_rec = r_ping.json()
        assert ping_rec["status"] == "delivered" and ping_rec["http_status"] == 200
        assert "INTERNAL_SECRET_BODY" not in r_ping.text

        # 6. Lifecycle webhook redacts accidental secrets/DSNs before signing & delivering
        res_hitl = dispatch_invoice_lifecycle_event(
            "invoice.awaiting_review",
            invoice_id="inv-push-001",
            payload={
                "invoice_id": "inv-push-001",
                "status": "awaiting_review",
                "debug_note": "dsn=postgresql://agent_app:TopSecret@pg:5432/db key=AKIAIOSFODNN7EXAMPLE",
            },
            blocking=True,
        )
        assert res_hitl and res_hitl[0]["status"] == "delivered"

        # 7. Inline SendMessage with push_notification_config triggers signed A2A task push!
        ans = a2a_client.send_message(
            "rag",
            "answer_audit_query",
            {"skill": "answer_audit_query", "question": "hello"},
            session_id="sess-inline-push",
            push_notification_config={"url": hook_url, "id": "inline-1", "token": "inline-tok"},
        )
        assert "answer" in ans

        deadline = time.time() + 3.0
        while len(received) < 3 and time.time() < deadline:
            time.sleep(0.05)

        assert len(received) >= 3
        secret = _get_hmac_secret()
        for hdrs, body in received:
            assert verify_webhook_signature(
                body,
                timestamp=int(hdrs["x-a2a-timestamp"]),
                signature_header=hdrs["x-a2a-signature"],
                secret=secret,
            )
            body_text = body.decode("utf-8")
            assert "TopSecret" not in body_text
            assert "AKIAIOSFODNN7EXAMPLE" not in body_text

        event_types_seen = {_json.loads(b.decode("utf-8")).get("eventType") for _, b in received}
        assert "push.test" in event_types_seen
        assert "invoice.awaiting_review" in event_types_seen

        # 8. Per-host outbound rate limiter blocks excess deliveries cleanly
        monkeypatch.setattr(s, "A2A_PUSH_RATE_LIMIT_PER_MIN", 1)
        PUSH_HOST_GUARD.reset()
        r1 = dispatch_invoice_lifecycle_event("invoice.approved", invoice_id="inv-rl-1", payload={}, blocking=True)
        r2 = dispatch_invoice_lifecycle_event("invoice.approved", invoice_id="inv-rl-2", payload={}, blocking=True)
        assert r1 and r1[0]["status"] == "delivered"
        assert r2 and r2[0]["status"] == "blocked" and "rate limit" in (r2[0].get("error_message") or "")

        # 9. Delivery audit log REST endpoint records all deliveries & DELETE cleans up
        r_dlv = rest_client.get("/a2a/push/deliveries?limit=20", headers=admin_hdr)
        assert r_dlv.status_code == 200
        dlvs = r_dlv.json()["deliveries"]
        assert any(d["event_type"] == "invoice.awaiting_review" and d["invoice_id"] == "inv-push-001" for d in dlvs)
        assert any(d["status"] == "blocked" for d in dlvs)

        r_del = rest_client.delete(f"/a2a/push/subscriptions/{sub_id}", headers=admin_hdr)
        assert r_del.status_code == 200 and r_del.json()["deleted"] is True
        log.info("PASS [9/9]: All push notification features & security controls verified end-to-end")
    finally:
        PUSH_SUBSCRIPTION_STORE.clear_memory()
        PUSH_DELIVERY_STORE.clear_memory()
        PUSH_HOST_GUARD.reset()
        httpd.shutdown()
        httpd.server_close()
