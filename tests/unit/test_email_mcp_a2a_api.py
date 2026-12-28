"""Unit tests for Email Monitoring integration with FastMCP Tool Plane (Streamable HTTP),
A2A Protocol v1.0+ (LangGraph Orchestrator skill & RBAC), and FastAPI REST/Webhook API.

Grouped log output: tests/unit/test_email_mcp_a2a_api.log
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from a2a_servers.common.auth import mint_service_token
from api.routes import routes as routes_mod
from config.config import get_settings
from core_agents import email_monitor
from integrations import mcp_client
from integrations.email_providers import EmailAccountConfig, NormalizedAttachment, NormalizedEmail
from mcp_servers.common.schemas import ScopeAuthorizationError
from tests.log_helper import capture_logs_to
from tests.unit.test_email_ingestion import StubProvider, _make_digital_pdf

log = logging.getLogger("test_email_mcp_a2a_api")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture module, MCP, A2A, API route, and email monitor logs."""
    with capture_logs_to(
        __file__,
        logger_names=("test_email_mcp_a2a_api", "mcp.audit", "a2a.audit", "api.routes.routes", "email.monitor"),
    ) as path:
        log.info("=== START: Email Monitoring FastMCP, A2A v1.0+ & REST/Webhook API Tests ===")
        yield path
        log.info("=== END: Email Monitoring FastMCP, A2A v1.0+ & REST/Webhook API Tests ===")


def _build_active_monitor_with_invoice() -> email_monitor.EmailMonitor:
    """Create an `EmailMonitor` with one stubbed invoice account and register it as active."""
    mon = email_monitor.EmailMonitor()
    acct = EmailAccountConfig(
        account_id="mcp-acct",
        email="ap@gmail.com",
        password=SecretStr("super-secret-pw"),
        idle_enabled=False,
    )
    pdf_bytes = _make_digital_pdf(["INVOICE INV-MCP-1", "PO-1004", "Vendor: HafenLogistik", "Total: EUR 1760.00"])
    em = NormalizedEmail(
        account_id="mcp-acct",
        source_id="imap:mcp-acct:INBOX:1:1",
        message_id="<mcp-1@vendor.com>",
        uid="1",
        folder="INBOX",
        sender="billing@hafenlogistik.de",
        subject="Invoice INV-MCP-1 PO-1004",
        attachments=(
            NormalizedAttachment(filename="mcp_inv.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),
        ),
    )
    mon.add_account(acct, provider=StubProvider("mcp-acct", batches=[[em]]), start_worker=False)
    email_monitor.set_active_email_monitor(mon)
    return mon


def test_fastmcp_streamable_http_email_tools_and_least_privilege_scopes(env):
    """Verify FastMCP email tools over Streamable HTTP enforce role scopes and redact secrets.

    Confirms `monitor_agent` discovers and invokes `doc.list_email_accounts`,
    `doc.poll_email_inboxes`, and `doc.list_email_messages` without leaking credentials, while
    `extractor_agent` cannot discover them and raises `ScopeAuthorizationError` on call.
    """
    log.info("--- [1/4] FastMCP Streamable HTTP: doc.list_email_accounts, doc.poll_email_inboxes, doc.list_email_messages & RBAC ---")
    mcp_client.clear_discovery_cache()
    mon = _build_active_monitor_with_invoice()
    try:
        # monitor_agent & email_monitor_agent discover all 3 email tools
        mon_tools = set(mcp_client.discover_tools("document", agent_role="monitor_agent"))
        assert {"doc.poll_email_inboxes", "doc.list_email_accounts", "doc.list_email_messages"} <= mon_tools

        # extractor_agent MUST NOT see or call email tools (least-privilege preserved!)
        ext_tools = set(mcp_client.discover_tools("document", agent_role="extractor_agent"))
        assert "doc.poll_email_inboxes" not in ext_tools
        assert "doc.list_email_accounts" not in ext_tools
        with pytest.raises(ScopeAuthorizationError):
            mcp_client.call_tool("document", "doc.poll_email_inboxes", {}, agent_role="extractor_agent")
        with pytest.raises(ScopeAuthorizationError):
            mcp_client.call_tool("document", "doc.list_email_accounts", {}, agent_role="extractor_agent")

        # List accounts via live Streamable HTTP -> zero secrets leaked
        accts = mcp_client.call_tool("document", "doc.list_email_accounts", {}, agent_role="monitor_agent")
        assert accts["count"] == 1
        assert accts["accounts"][0]["account_id"] == "mcp-acct"
        assert "super-secret-pw" not in json.dumps(accts)

        # Poll email inbox via live Streamable HTTP
        polled = mcp_client.call_tool("document", "doc.poll_email_inboxes", {"account_id": "mcp-acct"}, agent_role="monitor_agent")
        assert polled["fetched"] == 1 and polled["processed"] == 1 and polled["saved_files"] == 1

        # List audit email messages via live Streamable HTTP
        msgs = mcp_client.call_tool("document", "doc.list_email_messages", {"status": "processed"}, agent_role="monitor_agent")
        assert msgs["count"] >= 1
        assert msgs["messages"][0]["source_id"] == "imap:mcp-acct:INBOX:1:1"
    finally:
        mon.stop()
        email_monitor.set_active_email_monitor(None)
    log.info("PASS [1/4]: FastMCP email tools over Streamable HTTP & least-privilege RBAC verified")


def test_a2a_orchestrator_poll_email_inboxes_skill_and_rbac(env, mcp_http_server: str):
    """Verify A2A orchestrator advertises `poll_email_inboxes`, enforces 403 RBAC, and executes polls.

    Checks the orchestrator Agent Card skill list, verifies `readonly_client` receives HTTP 403 on
    `SendMessage`, and confirms `external_auditor` completes the task with expected poll metrics.
    """
    log.info("--- [2/4] A2A Protocol v1.0+: lg-invoice-auditor poll_email_inboxes skill & RBAC ---")
    base = mcp_http_server
    mon = _build_active_monitor_with_invoice()
    try:
        # 1. Agent Card advertises poll_email_inboxes
        card = httpx.get(f"{base}/a2a/v1/orchestrator/.well-known/agent-card.json", timeout=5.0).json()
        assert "poll_email_inboxes" in {s["id"] for s in card["skills"]}

        # 2. Unauthorized caller (readonly_client) is rejected with 403 Forbidden
        ro_tok = mint_service_token(subject="readonly_client", audience="lg-invoice-auditor")
        rpc_body = {
            "jsonrpc": "2.0",
            "id": "email-1",
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": "m-email-1",
                    "role": "ROLE_USER",
                    "parts": [{"data": {"skill": "poll_email_inboxes", "account_id": "mcp-acct"}}],
                }
            },
        }
        r_denied = httpx.post(
            f"{base}/a2a/v1/orchestrator",
            json=rpc_body,
            headers={"Authorization": f"Bearer {ro_tok}"},
            timeout=10.0,
        )
        assert r_denied.status_code == 403

        # 3. Authorized external_auditor executes poll_email_inboxes via A2A JSON-RPC -> MCP -> EmailMonitor
        ok_tok = mint_service_token(subject="external_auditor", audience="lg-invoice-auditor")
        r_ok = httpx.post(
            f"{base}/a2a/v1/orchestrator",
            json=rpc_body,
            headers={"Authorization": f"Bearer {ok_tok}"},
            timeout=15.0,
        )
        assert r_ok.status_code == 200
        res = r_ok.json()["result"]
        task = res.get("task", res)
        state = str(task["status"]["state"]).upper()
        assert "COMPLETED" in state
        art_data = task["artifacts"][0]["parts"][0]["data"]
        assert art_data["fetched"] == 1 and art_data["processed"] == 1 and art_data["saved_files"] == 1
    finally:
        mon.stop()
        email_monitor.set_active_email_monitor(None)
    log.info("PASS [2/4]: A2A v1.0+ poll_email_inboxes skill execution and 403 RBAC verified")


def test_rest_api_dynamic_accounts_poll_messages_retry_and_health(env, monkeypatch: pytest.MonkeyPatch):
    """Verify FastAPI email account CRUD, polling, message listing, retry reset, and `/health` fields.

    Stubs `build_email_provider` with `StubProvider` and exercises `/email/poll` (409 before
    setup), `POST/GET/DELETE /email/accounts` (verifying password redaction), `/health`,
    `/email/messages`, and `/email/messages/{id}/retry` (404 and 200).
    """
    log.info("--- [3/4] FastAPI REST: /email/accounts CRUD, /email/poll, /email/messages, /retry & /health ---")
    _, repo, _, _ = env
    app = FastAPI()
    app.include_router(routes_mod.router)
    app.state.monitor = SimpleNamespace(is_alive=lambda: True, scan_once=lambda: 0)
    monkeypatch.setattr(routes_mod, "check_dependencies", lambda: {"postgres": True, "qdrant": True, "redis": True, "mock_erp": True})

    # Stub build_email_provider so runtime POST /email/accounts uses an in-memory provider
    pdf_bytes = _make_digital_pdf(["INVOICE INV-API-1", "PO-1004", "Total: USD 333.00"])
    def _fake_builder(acct: EmailAccountConfig):
        em = NormalizedEmail(
            account_id=acct.account_id or "a",
            source_id=f"imap:{acct.account_id}:INBOX:1:1",
            uid="1",
            sender="vendor@api.com",
            subject="Invoice INV-API-1",
            attachments=(NormalizedAttachment(filename="api_inv.pdf", mime_type="application/pdf", content=pdf_bytes, size_bytes=len(pdf_bytes)),),
        )
        return StubProvider(acct.account_id or "a", batches=[[em]])

    import integrations.email_providers as ep_mod
    monkeypatch.setattr(ep_mod, "build_email_provider", _fake_builder)

    with TestClient(app) as client:
        # Before adding any account, /email/poll returns 409
        email_monitor.set_active_email_monitor(None)
        assert client.post("/email/poll").status_code == 409

        # Dynamically bring ANY email ID into the project at runtime
        r_add = client.post(
            "/email/accounts",
            json={
                "email": "finance@custom-logistics.co",
                "password": "my-secret-password",
                "idle_enabled": False,
                "poll_interval_seconds": 60.0,
            },
        )
        assert r_add.status_code == 201
        created = r_add.json()
        aid = created["account_id"]
        assert created["host"] == "imap.custom-logistics.co"
        assert "my-secret-password" not in r_add.text

        # GET /health includes email_monitor_alive & count
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["email_monitor_alive"] is True
        assert r_health.json()["email_accounts_count"] == 1

        # GET /email/accounts lists it with zero secrets
        r_list = client.get("/email/accounts")
        assert r_list.status_code == 200 and r_list.json()["count"] == 1
        assert "my-secret-password" not in r_list.text

        # POST /email/poll triggers poll on that account
        r_poll = client.post("/email/poll", params={"account_id": aid})
        assert r_poll.status_code == 200
        assert r_poll.json()["processed"] + r_poll.json()["skipped_existing"] >= 1

        # GET /email/messages shows durable record
        r_msgs = client.get("/email/messages")
        assert r_msgs.status_code == 200 and len(r_msgs.json()) >= 1

        # Retry endpoint: 404 on unknown, 200 on retry_exhausted
        assert client.post("/email/messages/missing:id/retry").status_code == 404
        repo.record_email_outcome(
            provider="imap", account_id=aid, source_id="imap:x:INBOX:1:99",
            message_id=None, uid="99", folder="INBOX", sender=None, subject=None,
            received_at=None, status="transient_error", error_code="Timeout", error_message="err", max_retries=1,
        )
        r_retry = client.post("/email/messages/imap:x:INBOX:1:99/retry")
        assert r_retry.status_code == 200 and r_retry.json()["status"] == "transient_error"

        # DELETE /email/accounts/{account_id}
        r_del = client.delete(f"/email/accounts/{aid}")
        assert r_del.status_code == 200 and r_del.json()["removed"] is True
        assert client.delete(f"/email/accounts/{aid}").status_code == 404

        # Runtime POST /email/accounts with include_spam=True registers both INBOX & [Gmail]/Spam
        r_spam_add = client.post(
            "/email/accounts",
            json={
                "email": "ap-spam-optin@gmail.com",
                "password": "app-password-16ch",
                "include_spam": True,
                "idle_enabled": False,
                "poll_interval_seconds": 60.0,
            },
        )
        assert r_spam_add.status_code == 201
        spam_created = r_spam_add.json()
        assert spam_created["folder"] == "INBOX"
        assert spam_created["spam_folder"] == "[Gmail]/Spam"
        assert spam_created["spam_account_id"] and spam_created["spam_account_id"] != spam_created["account_id"]
        assert client.get("/email/accounts").json()["count"] == 2

        if getattr(app.state, "email_monitor", None):
            app.state.email_monitor.stop()
    log.info("PASS [3/4]: REST API /email/accounts, /email/poll, /email/messages, /retry & /health verified")


def test_rest_api_inbound_email_webhook_hmac_and_ingestion(env, monkeypatch: pytest.MonkeyPatch):
    """Verify `POST /webhooks/email/{provider}` enforces HMAC-SHA256 verification before ingestion.

    Asserts HTTP 503 when `EMAIL_WEBHOOK_SECRET` is unset, HTTP 401 on an invalid
    `X-Email-Signature`, and HTTP 200 with attachment saved to `INCOMING_DIR` on a valid digest.
    """
    log.info("--- [4/4] FastAPI POST /webhooks/email/{provider}: 503 unconfigured, 401 bad sig, 200 valid HMAC ---")
    s = get_settings()
    app = FastAPI()
    app.include_router(routes_mod.router)

    pdf_bytes = _make_digital_pdf(["INVOICE INV-WH-API", "PO-1004", "Total: EUR 650.00"])
    payload = {
        "event_id": "evt-api-7",
        "from": "billing@vendor.com",
        "subject": "Invoice INV-WH-API PO-1004",
        "attachments": [
            {
                "filename": "wh_api.pdf",
                "content_type": "application/pdf",
                "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")

    with TestClient(app) as client:
        monkeypatch.setattr(s, "EMAIL_WEBHOOK_SECRET", None)
        assert client.post("/webhooks/email/sendgrid", content=raw).status_code == 503

        secret = "whsec_live_hmac_key"
        monkeypatch.setattr(s, "EMAIL_WEBHOOK_SECRET", SecretStr(secret))
        assert client.post("/webhooks/email/sendgrid", content=raw, headers={"X-Email-Signature": "bad"}).status_code == 401

        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        r_ok = client.post("/webhooks/email/sendgrid", content=raw, headers={"X-Email-Signature": sig})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "processed" and body["saved_files"] == 1
        assert (s.INCOMING_DIR / "wh_api.pdf").exists()
    log.info("PASS [4/4]: Inbound webhook endpoint security (503/401) & live ingestion (200) verified")
