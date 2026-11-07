"""
Askrab Application Settings.

Loads all configuration from environment variables / .env file.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central settings object — loaded once and cached."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── LLM (Custom self-hosted OpenAI-compatible) ──────────────────────
    llm_base_url: str = "https://llm.saranshh.me/v1"
    llm_api_key: str = "<api-key>"
    llm_chat_model: str = "gemma"
    llm_code_model: str = "gemma"
    llm_router_model: str = "gemma"
    llm_rewriter_model: str = "gemma"

    # ── Legacy Groq (kept for backwards compatibility, unused) ───────────
    groq_api_key: str = ""
    groq_chat_model: str = "llama-3.1-8b-instant"
    groq_code_model: str = "llama-3.1-8b-instant"
    groq_router_model: str = "llama-3.1-8b-instant"
    groq_rewriter_model: str = "llama-3.1-8b-instant"

    # ── MongoDB ─────────────────────────────────────────────────────────
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db_name: str = "askrab"

    # ── JWT Auth ────────────────────────────────────────────────────────
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7

    # ── App ─────────────────────────────────────────────────────────────
    app_env: str = "development"
    cors_origins: str = "http://localhost:5173,http://localhost:3000,https://askra.sakshamsahu.me"

    # Comma-separated emails that are granted the admin role + all departments on
    # registration (bootstrap only). Everyone else registers as a general employee.
    bootstrap_admin_emails: str = ""

    # ── Limits ──────────────────────────────────────────────────────────
    max_upload_mb: int = 25
    max_query_chars: int = 4000

    # ── File Storage ────────────────────────────────────────────────────
    upload_dir: str = "./uploads"
    faiss_index_dir: str = "./faiss_store"

    # ── Pipeline Thresholds ─────────────────────────────────────────────
    hallucination_threshold: float = 0.3
    confidence_threshold: float = 5.5

    # ── Pipeline & Resource Tuning (Optimized for 512MB RAM) ───────────
    reranker_enabled: bool = True
    reranker_model: str = "ms-marco-TinyBERT-L-2-v2"
    embedding_model: str = "all-MiniLM-L6-v2"
    max_pipeline_workers: int = 4

    # ── OCR (Unlimited-OCR via SGLang) ─────────────────────────────────
    ocr_server_url: str = "http://127.0.0.1:10000"
    ocr_enabled: bool = True

    @property
    def clean_mongodb_uri(self) -> str:
        """Sanitizes MongoDB URI: strips whitespace, newlines, quotes, and accidental prefixes."""
        uri = self.mongodb_uri.strip().strip("'\"")
        if uri.startswith("MONGODB_URI="):
            uri = uri[len("MONGODB_URI="):].strip().strip("'\"")
        return "".join(uri.split())

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in ("production", "prod")

    @property
    def bootstrap_admin_list(self) -> list[str]:
        return [e.strip().lower() for e in self.bootstrap_admin_emails.split(",") if e.strip()]

    def validate_for_runtime(self) -> None:
        """Refuse to boot in production with insecure defaults."""
        if self.is_production and (
            self.jwt_secret in ("change-me-in-production", "", "secret") or len(self.jwt_secret) < 32
        ):
            raise RuntimeError(
                "JWT_SECRET must be set to a random value of at least 32 characters in production."
            )

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached Settings singleton."""
    return Settings()
