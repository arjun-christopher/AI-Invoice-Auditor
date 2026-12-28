"""Runtime configuration. Every value comes from the environment (compose
passes them from .env). Neither secrets nor primary LLM/embedding model IDs
have hardcoded defaults, so missing values fail fast at startup."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-backed runtime settings for database, LLM, MCP, A2A, email, and observability."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=True)

    # ---- postgres
    POSTGRES_HOST: str = "postgres"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str
    AGENT_DB_USER: str
    AGENT_DB_PASSWORD: SecretStr
    READER_DB_USER: str
    READER_DB_PASSWORD: SecretStr
    DB_POOL_MIN: int = 1
    DB_POOL_MAX: int = 10

    # ---- other services (always service names, never localhost / IPs)
    QDRANT_URL: str = "http://qdrant:6333"
    QDRANT_COLLECTION: str = "invoices"
    REDIS_URL: str = "redis://redis:6379/0"
    ERP_BASE_URL: str = "http://mock-erp:8000"
    ERP_TIMEOUT_SECONDS: float = 5.0
    STREAMLIT_URL: str = "http://streamlit-ui:8501"

    # ---- LLM (LiteLLM Router -> AWS Bedrock primary, or local Ollama fallback when AWS unset)
    AWS_REGION_NAME: str = "us-east-1"
    LLM_REASONING_MODEL: str
    LLM_TRANSLATION_MODEL: str
    LLM_RAG_MODEL: str
    LLM_FAST_MODEL: str
    LLM_VISION_MODEL: str = ""
    LLM_CHAT_FALLBACKS: str = ""
    EMBEDDING_MODEL: str
    EMBEDDING_DIM: int = Field(1024, gt=0)
    EMBEDDING_EVAL_MODEL: str = ""
    RERANK_MODEL: str = ""
    LLM_TIMEOUT_SECONDS: float = 60.0
    LLM_MAX_RETRIES: int = 3
    LLM_ROUTING_STRATEGY: str = "latency-based-routing"
    LLM_ALLOWED_FAILS: int = Field(2, ge=0)
    LLM_COOLDOWN_SECONDS: float = Field(60.0, ge=0)

    # ---- Optional local Ollama fallback (used ONLY after all primary/cloud models fail)
    OLLAMA_API_BASE: str = ""
    LLM_OLLAMA_TRANSLATION_MODEL: str = ""
    LLM_OLLAMA_FALLBACK_MODEL: str = ""
    OLLAMA_EMBEDDING_MODEL: str = ""
    OLLAMA_AUTO_SETUP: bool = True
    OLLAMA_TIMEOUT_SECONDS: float = Field(240.0, gt=0)

    # ---- filesystem
    INCOMING_DIR: Path = Path("/data/incoming")
    PROCESSED_DIR: Path = Path("/data/processed")
    FAILED_DIR: Path = Path("/data/failed")
    METADATA_DIR: Path = Path("/data/metadata")  # e-mail metadata .json files
    REPORTS_DIR: Path = Path("/outputs/reports")
    LOGS_DIR: Path = Path("/logs")
    CONFIG_DIR: Path = Path("/app/config")
    PROMPTS_DIR: Path = Path("/app/prompts")

    # ---- runtime
    POLL_INTERVAL_SECONDS: float = Field(3.0, gt=0)
    FILE_STABLE_SECONDS: float = Field(2.0, ge=0)  # size+mtime unchanged this long => fully copied
    MAX_CONCURRENT_INVOICES: int = Field(2, ge=1)
    MAX_FILE_SIZE_MB: int = Field(50, ge=1)
    STARTUP_TIMEOUT_SECONDS: float = 90.0
    LOG_LEVEL: str = "INFO"
    MONITOR_ENABLED: bool = True

    # ---- automatic real-time log collector (enabled in compose.yaml -> writes to /logs)
    LOG_COLLECTOR_ENABLED: bool = False
    LOG_COLLECTOR_PROJECT: str = "invoice-auditor"
    LOG_COLLECTOR_TAIL: str = "200"
    LOG_METRICS_INTERVAL_SECONDS: float = Field(60.0, ge=0)
    LOG_MAX_FILE_MB: float = Field(25.0, ge=0)
    LOG_MAX_FILES: int = Field(30, ge=0)
    DOCKER_SOCKET_PATH: str = "/var/run/docker.sock"

    # ---- FastMCP tool plane (Streamable HTTP mounted on agent:8000 at /mcp/v1/{document,validation,rag})
    MCP_ENABLED: bool = True
    MCP_FALLBACK_LOCAL: bool = True
    MCP_DOCUMENT_URL: str = "http://127.0.0.1:8000/mcp/v1/document"
    MCP_VALIDATION_URL: str = "http://127.0.0.1:8000/mcp/v1/validation"
    MCP_RAG_URL: str = "http://127.0.0.1:8000/mcp/v1/rag"
    MCP_TIMEOUT_FAST_SECONDS: float = Field(10.0, gt=0)
    MCP_TIMEOUT_ERP_SECONDS: float = Field(15.0, gt=0)
    MCP_TIMEOUT_LLM_SECONDS: float = Field(300.0, gt=0)
    MCP_TIMEOUT_HEAVY_SECONDS: float = Field(300.0, gt=0)
    MCP_MAX_RETRIES: int = Field(2, ge=0)

    # ---- Agent-to-Agent (A2A) Protocol v1.0+ & Hybrid Google ADK Specialist Gateway
    A2A_ENABLED: bool = True
    A2A_VALIDATION_ENABLED: bool = True
    A2A_RAG_ENABLED: bool = True
    A2A_FALLBACK_LOCAL: bool = True
    A2A_ORCHESTRATOR_URL: str = "http://127.0.0.1:8000/a2a/v1/orchestrator"
    A2A_VALIDATION_URL: str = "http://127.0.0.1:8000/a2a/v1/validation"
    A2A_RAG_URL: str = "http://127.0.0.1:8000/a2a/v1/rag"
    A2A_PUBLIC_BASE_URL: str = ""
    A2A_SERVE_AGENTS: str = "orchestrator,validation,rag"
    A2A_AUTH_MODE: str = "hmac"
    A2A_SERVICE_SECRET: SecretStr = SecretStr("")
    A2A_JWT_JWKS_URL: str = ""
    A2A_JWT_PUBLIC_KEY: str = ""
    A2A_JWT_ISSUER: str = "invoice-auditor"
    A2A_PUSH_NOTIFICATIONS_ENABLED: bool = True
    A2A_PUSH_ALLOWED_HOSTS: str = ""
    A2A_PUSH_DEFAULT_URL: str = ""
    A2A_PUSH_DEFAULT_TOKEN: SecretStr = SecretStr("")
    A2A_PUSH_TIMEOUT_SECONDS: float = Field(5.0, gt=0)
    A2A_PUSH_MAX_RETRIES: int = Field(3, ge=1)
    A2A_PUSH_MAX_SUBSCRIPTIONS: int = Field(50, ge=1)
    A2A_PUSH_MAX_PAYLOAD_BYTES: int = Field(262_144, ge=1024)
    A2A_PUSH_RATE_LIMIT_PER_MIN: int = Field(60, ge=1)
    A2A_MAX_REQUEST_BYTES: int = Field(2_097_152, ge=1024)
    A2A_MAX_CONCURRENT_TASKS: int = Field(8, ge=1)
    A2A_TIMEOUT_DISCOVERY_SECONDS: float = Field(5.0, gt=0)
    A2A_TIMEOUT_VALIDATION_SECONDS: float = Field(120.0, gt=0)
    A2A_TIMEOUT_RAG_SECONDS: float = Field(90.0, gt=0)
    A2A_STREAM_HEARTBEAT_SECONDS: float = Field(15.0, gt=0)
    A2A_TASK_RETENTION_HOURS: int = Field(168, ge=1)
    A2A_CARD_CACHE_TTL_SECONDS: float = Field(300.0, gt=0)

    # ---- IMAP / Multi-Account Email Invoice Ingestion (disabled by default for clean checkout)
    IMAP_ENABLED: bool = False
    IMAP_HOST: str = ""
    IMAP_PORT: int = Field(993, ge=1, le=65535)
    IMAP_USE_SSL: bool = True
    IMAP_STARTTLS: bool = False
    IMAP_ALLOW_INSECURE: bool = False
    IMAP_USERNAME: str = ""
    IMAP_PASSWORD: SecretStr | None = None
    IMAP_FOLDER: str = "INBOX"
    IMAP_INCLUDE_SPAM: bool = False
    IMAP_SPAM_FOLDER: str = ""
    IMAP_POLL_INTERVAL_SECONDS: float = Field(10.0, gt=0)
    IMAP_IDLE_ENABLED: bool = True
    IMAP_IDLE_TIMEOUT_SECONDS: float = Field(240.0, ge=5.0, le=1500.0)
    IMAP_BATCH_LIMIT: int = Field(100, ge=1, le=2000)
    IMAP_TIMEOUT_SECONDS: float = Field(30.0, gt=0)
    IMAP_CONNECTIONS_PER_ACCOUNT: int = Field(4, ge=1, le=16)
    IMAP_FETCH_CRITERIA: str = "UNSEEN"
    IMAP_MARK_SEEN_ON_INVOICE: bool = True
    IMAP_MARK_SEEN_ON_TERMINAL: bool = False
    IMAP_PROCESSED_FOLDER: str = ""
    IMAP_DISCARDED_FOLDER: str = ""
    IMAP_OUTPUT_DIR: Path | None = None
    IMAP_NORMALIZE_TO_PDF: bool = False
    IMAP_MAX_RETRIES: int = Field(5, ge=1, le=20)
    # Multi-account JSON array or file path: any number of email IDs monitored concurrently
    IMAP_ACCOUNTS_JSON: str = ""
    IMAP_ACCOUNTS_FILE: Path | None = None
    # High-throughput parallel email ingestion worker pool
    EMAIL_MAX_WORKERS: int = Field(16, ge=1, le=64)
    EMAIL_MAX_IN_FLIGHT: int = Field(256, ge=1, le=4096)
    EMAIL_DEDUP_CACHE_SIZE: int = Field(50_000, ge=100, le=500_000)
    EMAIL_WEBHOOK_SECRET: SecretStr | None = None

    # ---- Responsible AI (RAI) Guardrails (Lakera Guard v2 + Guardrails AI + local fallback)
    GUARDRAILS_ENABLED: bool = True
    LAKERA_GUARD_API_KEY: SecretStr | None = None
    LAKERA_GUARD_PROJECT_ID: str = ""
    LAKERA_GUARD_URL: str = "https://api.lakera.ai/v2/guard"

    # ---- Observability (Langfuse Cloud OTel Tracing + Prometheus /metrics)
    LANGFUSE_ENABLED: bool = True
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: SecretStr | None = None
    LANGFUSE_BASE_URL: str = "https://cloud.langfuse.com"
    LANGFUSE_ENVIRONMENT: str = "development"
    LANGFUSE_CAPTURE_CONTENT: str = "masked"  # masked | metadata_only | full
    LANGFUSE_SAMPLE_RATE: float = Field(1.0, ge=0.0, le=1.0)
    LANGFUSE_TIMEOUT_SECONDS: int = Field(5, ge=1, le=60)
    METRICS_ENABLED: bool = True

    # ------------------------------------------------------------------
    @model_validator(mode="after")
    def _validate_imap_settings(self) -> Settings:
        """Validate IMAP credentials and transport flags when ``IMAP_ENABLED`` is true."""
        if not self.IMAP_ENABLED:
            return self
        has_multi = bool((self.IMAP_ACCOUNTS_JSON or "").strip()) or self.IMAP_ACCOUNTS_FILE is not None
        has_single = bool((self.IMAP_USERNAME or "").strip())
        if not has_multi and not has_single:
            # Allow runtime-only dynamic registration via POST /email/accounts when neither is configured,
            # unless partial legacy credentials were supplied.
            if (self.IMAP_HOST or "").strip() or self.IMAP_PASSWORD is not None:
                raise ValueError(
                    "IMAP_ENABLED=true with partial legacy settings requires IMAP_USERNAME and IMAP_PASSWORD"
                )
            return self
        if has_single:
            pw = self.IMAP_PASSWORD.get_secret_value().strip() if self.IMAP_PASSWORD else ""
            if not pw:
                raise ValueError("IMAP_PASSWORD is required when IMAP_ENABLED=true and IMAP_USERNAME is set")
        if self.IMAP_USE_SSL and self.IMAP_STARTTLS:
            raise ValueError("IMAP_USE_SSL and IMAP_STARTTLS cannot both be true")
        return self

    @property
    def email_output_dir(self) -> Path:
        """Directory where ingested email attachments are written (defaults to ``INCOMING_DIR``)."""
        return self.IMAP_OUTPUT_DIR or self.INCOMING_DIR

    @property
    def rules_path(self) -> Path:
        """Absolute path to ``rules.yaml`` inside ``CONFIG_DIR``."""
        return self.CONFIG_DIR / "rules.yaml"

    @property
    def pipeline_path(self) -> Path:
        """Absolute path to ``pipeline.yaml`` inside ``CONFIG_DIR``."""
        return self.CONFIG_DIR / "pipeline.yaml"

    @property
    def prompts_dir(self) -> Path:
        """Directory containing Jinja2 Markdown prompt templates."""
        return self.PROMPTS_DIR

    @property
    def personas_dir(self) -> Path:
        """Directory containing YAML agent persona definitions."""
        return self.CONFIG_DIR / "personas"

    def _dsn(self, user: str, password: SecretStr) -> str:
        """Build a URL-encoded PostgreSQL connection DSN for the given role credentials."""
        pw = quote(password.get_secret_value(), safe="")
        return (
            f"postgresql://{quote(user, safe='')}:{pw}@{self.POSTGRES_HOST}:" f"{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    @property
    def agent_dsn(self) -> str:
        """PostgreSQL DSN using the read-write agent database role."""
        return self._dsn(self.AGENT_DB_USER, self.AGENT_DB_PASSWORD)

    @property
    def reader_dsn(self) -> str:
        """PostgreSQL DSN using the read-only SQL query database role."""
        return self._dsn(self.READER_DB_USER, self.READER_DB_PASSWORD)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide cached ``Settings`` instance loaded from environment variables."""
    return Settings()  # type: ignore[call-arg]
