"""Service-to-service Bearer authentication (HMAC-SHA256 / JWT RS256-ES256 / none)
and per-agent skill-level RBAC allowlists (see docs/features/a2a_protocol.md).
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass

import jwt
from jwt import PyJWKClient

from a2a_servers.common.errors import A2AAuthError, A2AScopeError
from config.config import get_settings

log = logging.getLogger("a2a.auth")

_EPHEMERAL_LOCK = threading.Lock()
_EPHEMERAL_SECRET: str | None = None
_JWKS_CLIENTS: dict[str, PyJWKClient] = {}

# Canonical agent audiences
AGENT_AUDIENCES: dict[str, str] = {
    "orchestrator": "lg-invoice-auditor",
    "validation": "adk-validation-agent",
    "rag": "adk-rag-agent",
}

# Per-caller skill RBAC allowlists
# Keys are normalized subject / caller role names; values are sets of permitted skill IDs
# (or "*" for full internal platform authority).
CALLER_SKILL_RBAC: dict[str, frozenset[str]] = {
    "langgraph_orchestrator": frozenset({
        "validate_invoice",
        "check_invoice_completeness",
        "verify_erp_match",
        "answer_audit_query",
        "explain_invoice_discrepancies",
        "audit_invoice",
        "submit_hitl_decision",
        "revalidate_invoice",
        "ask_audit_assistant",
        "poll_email_inboxes",
    }),
    "streamlit_ui": frozenset({
        "ask_audit_assistant",
        "submit_hitl_decision",
        "revalidate_invoice",
        "answer_audit_query",
        "explain_invoice_discrepancies",
        "poll_email_inboxes",
    }),
    "external_auditor": frozenset({
        "audit_invoice",
        "submit_hitl_decision",
        "revalidate_invoice",
        "ask_audit_assistant",
        "validate_invoice",
        "check_invoice_completeness",
        "verify_erp_match",
        "answer_audit_query",
        "explain_invoice_discrepancies",
        "poll_email_inboxes",
    }),
    "adk_validation_agent": frozenset({
        "validate_invoice",
        "check_invoice_completeness",
        "verify_erp_match",
    }),
    "adk_rag_agent": frozenset({
        "answer_audit_query",
        "explain_invoice_discrepancies",
        "poll_email_inboxes",
    }),
    "readonly_client": frozenset({
        "answer_audit_query",
        "explain_invoice_discrepancies",
        "ask_audit_assistant",
        "check_invoice_completeness",
    }),
    "a2a_admin": frozenset({"*"}),
}

# Which agents each caller role is permitted to invoke (even for task/card operations without skill_id)
CALLER_AGENT_RBAC: dict[str, frozenset[str]] = {
    "langgraph_orchestrator": frozenset({"orchestrator", "validation", "rag"}),
    "streamlit_ui": frozenset({"orchestrator", "rag"}),
    "external_auditor": frozenset({"orchestrator", "validation", "rag"}),
    "adk_validation_agent": frozenset({"validation"}),
    "adk_rag_agent": frozenset({"rag"}),
    "readonly_client": frozenset({"orchestrator", "validation", "rag"}),
    "a2a_admin": frozenset({"orchestrator", "validation", "rag"}),
}


@dataclass(frozen=True)
class A2ACallerIdentity:
    """Verified identity extracted from an A2A Bearer token (subject, target audience, scopes, auth mode)."""

    subject: str
    audience: str
    scopes: frozenset[str]
    auth_mode: str


def _get_hmac_secret() -> str:
    """Return configured A2A_SERVICE_SECRET, or a process-local ephemeral secret in dev."""
    global _EPHEMERAL_SECRET
    raw = get_settings().A2A_SERVICE_SECRET.get_secret_value().strip()
    if raw:
        return raw
    with _EPHEMERAL_LOCK:
        if _EPHEMERAL_SECRET is None:
            _EPHEMERAL_SECRET = secrets.token_urlsafe(32)
            log.info("event=a2a_ephemeral_secret_initialized mode=hmac")
        return _EPHEMERAL_SECRET


def reset_ephemeral_secret_for_tests() -> None:
    """Clear the cached process-local ephemeral HMAC secret for isolated test runs."""
    global _EPHEMERAL_SECRET
    with _EPHEMERAL_LOCK:
        _EPHEMERAL_SECRET = None


def audience_for_agent(agent_key: str) -> str:
    """Map an internal ``agent_key`` to its canonical JWT audience claim value."""
    key = agent_key.strip().lower()
    return AGENT_AUDIENCES.get(key, key)


def mint_service_token(
    *,
    subject: str = "langgraph_orchestrator",
    audience: str = "adk-validation-agent",
    scopes: list[str] | None = None,
    ttl_seconds: int = 300,
) -> str:
    """Mint a short-lived HMAC-SHA256 Bearer token for internal service-to-service A2A calls."""
    now = int(time.time())
    payload = {
        "iss": get_settings().A2A_JWT_ISSUER,
        "sub": subject,
        "aud": audience,
        "iat": now,
        "exp": now + max(1, int(ttl_seconds)),
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    return jwt.encode(payload, _get_hmac_secret(), algorithm="HS256")


def _extract_bearer(auth_header: str | None) -> str:
    """Extract the raw token from an ``Authorization: Bearer <token>`` header or raise ``A2AAuthError``."""
    if not auth_header:
        raise A2AAuthError("Missing Authorization Bearer token")
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise A2AAuthError("Invalid Authorization header; expected 'Bearer <token>'")
    return parts[1].strip()


def _parse_scopes(claims: dict) -> frozenset[str]:
    """Parse space-delimited or list-typed ``scope``/``scopes`` JWT claims into a frozenset."""
    raw = claims.get("scope") or claims.get("scopes") or ""
    if isinstance(raw, list):
        return frozenset(str(x).strip() for x in raw if str(x).strip())
    return frozenset(tok for tok in str(raw).split() if tok)


def verify_bearer_token(auth_header: str | None, *, expected_agent: str) -> A2ACallerIdentity:
    """Verify the Bearer token according to ``A2A_AUTH_MODE`` (hmac | jwt | none)."""
    s = get_settings()
    mode = (s.A2A_AUTH_MODE or "hmac").strip().lower()
    expected_aud = audience_for_agent(expected_agent)

    if mode == "none":
        return A2ACallerIdentity(
            subject="langgraph_orchestrator",
            audience=expected_aud,
            scopes=frozenset({"*"}),
            auth_mode="none",
        )

    token = _extract_bearer(auth_header)

    if mode == "hmac":
        try:
            claims = jwt.decode(
                token,
                _get_hmac_secret(),
                algorithms=["HS256"],
                audience=expected_aud,
                issuer=s.A2A_JWT_ISSUER,
                options={"require": ["exp", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise A2AAuthError("A2A Bearer token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise A2AAuthError(f"A2A token audience mismatch (expected {expected_aud})") from exc
        except jwt.PyJWTError as exc:
            raise A2AAuthError(f"Invalid A2A HMAC Bearer token: {exc}") from exc

        return A2ACallerIdentity(
            subject=str(claims["sub"]).strip(),
            audience=expected_aud,
            scopes=_parse_scopes(claims),
            auth_mode="hmac",
        )

    if mode == "jwt":
        pub_key = (s.A2A_JWT_PUBLIC_KEY or "").strip()
        jwks_url = (s.A2A_JWT_JWKS_URL or "").strip()
        if not pub_key and not jwks_url:
            raise A2AAuthError("A2A_AUTH_MODE=jwt requires A2A_JWT_PUBLIC_KEY or A2A_JWT_JWKS_URL")
        try:
            if pub_key:
                key: object = pub_key
            else:
                client = _JWKS_CLIENTS.get(jwks_url)
                if client is None:
                    client = PyJWKClient(jwks_url)
                    _JWKS_CLIENTS[jwks_url] = client
                key = client.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,  # type: ignore[arg-type]
                algorithms=["RS256", "ES256"],
                audience=expected_aud,
                issuer=s.A2A_JWT_ISSUER,
                options={"require": ["exp", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise A2AAuthError("A2A JWT Bearer token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise A2AAuthError(f"A2A JWT audience mismatch (expected {expected_aud})") from exc
        except jwt.PyJWTError as exc:
            raise A2AAuthError(f"Invalid A2A JWT Bearer token: {exc}") from exc

        return A2ACallerIdentity(
            subject=str(claims["sub"]).strip(),
            audience=expected_aud,
            scopes=_parse_scopes(claims),
            auth_mode="jwt",
        )

    raise A2AAuthError(f"Unsupported A2A_AUTH_MODE: {mode!r}")


def authorize_agent_access(identity: A2ACallerIdentity, agent_key: str) -> None:
    """Verify authenticated caller is allowed to talk to ``agent_key``."""
    if identity.auth_mode == "none":
        return
    subj = identity.subject.strip().lower()
    allowed_agents = CALLER_AGENT_RBAC.get(subj)
    if allowed_agents is None or agent_key.strip().lower() not in allowed_agents:
        raise A2AScopeError(f"caller {identity.subject!r} is not authorized to access A2A agent {agent_key!r}")


def authorize_skill(identity: A2ACallerIdentity, agent_key: str, skill_id: str | None) -> None:
    """Enforce per-agent skill-level RBAC allowlist (Sec 7.1)."""
    if identity.auth_mode == "none":
        return
    authorize_agent_access(identity, agent_key)
    if not skill_id:
        return
    subj = identity.subject.strip().lower()
    allowed_skills = CALLER_SKILL_RBAC.get(subj, frozenset())
    if "*" in allowed_skills:
        return
    if skill_id not in allowed_skills:
        raise A2AScopeError(
            f"caller {identity.subject!r} is not authorized to invoke skill {skill_id!r} on {agent_key!r}"
        )
    # If the token also carries explicit narrow scopes, ensure skill is permitted there too
    if identity.scopes and "*" not in identity.scopes:
        if skill_id not in identity.scopes and f"a2a:{skill_id}" not in identity.scopes and f"a2a:{agent_key}" not in identity.scopes:
            raise A2AScopeError(
                f"token scopes {sorted(identity.scopes)} do not permit skill {skill_id!r}"
            )
