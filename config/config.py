"""Runtime configuration. Every value comes from the environment (compose
passes them from .env). Neither secrets nor primary LLM/embedding model IDs
have hardcoded defaults, so missing values fail fast at startup."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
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

    # ---- LLM (LiteLLM Router -> AWS Bedrock; reads AWS_* and model IDs from the environment / .env)
    AWS_REGION_NAME: str
    LLM_REASONING_MODEL: str
    LLM_TRANSLATION_MODEL: str
    LLM_RAG_MODEL: str
    LLM_FAST_MODEL: str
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

    # ---- filesystem
    INCOMING_DIR: Path = Path("/data/incoming")
    PROCESSED_DIR: Path = Path("/data/processed")
    FAILED_DIR: Path = Path("/data/failed")
    METADATA_DIR: Path = Path("/data/metadata")   # e-mail metadata .json files
    REPORTS_DIR: Path = Path("/outputs/reports")
    LOGS_DIR: Path = Path("/logs")
    CONFIG_DIR: Path = Path("/app/config")
    PROMPTS_DIR: Path = Path("/app/prompts")

    # ---- runtime
    POLL_INTERVAL_SECONDS: float = Field(3.0, gt=0)
    FILE_STABLE_SECONDS: float = Field(2.0, ge=0)    # size+mtime unchanged this long => fully copied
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

    # ------------------------------------------------------------------
    @property
    def rules_path(self) -> Path:
        return self.CONFIG_DIR / "rules.yaml"

    @property
    def pipeline_path(self) -> Path:
        return self.CONFIG_DIR / "pipeline.yaml"

    @property
    def prompts_dir(self) -> Path:
        return self.PROMPTS_DIR

    @property
    def personas_dir(self) -> Path:
        return self.CONFIG_DIR / "personas"

    def _dsn(self, user: str, password: SecretStr) -> str:
        pw = quote(password.get_secret_value(), safe="")
        return (f"postgresql://{quote(user, safe='')}:{pw}@{self.POSTGRES_HOST}:"
                f"{self.POSTGRES_PORT}/{self.POSTGRES_DB}")

    @property
    def agent_dsn(self) -> str:
        return self._dsn(self.AGENT_DB_USER, self.AGENT_DB_PASSWORD)

    @property
    def reader_dsn(self) -> str:
        return self._dsn(self.READER_DB_USER, self.READER_DB_PASSWORD)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
