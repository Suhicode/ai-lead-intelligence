"""
Hardened Settings
==================
Centralizes all configuration with validation, type safety, and production defaults.
"""
import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_URL:       str   = os.getenv("DATABASE_URL", "sqlite:///./ai_lead.db")
    PGVECTOR_ENABLED:   bool  = os.getenv("PGVECTOR_ENABLED", "false").lower() == "true"

    # ── LLM ──────────────────────────────────────────────────────────────────
    LLM_PROVIDER:       str   = os.getenv("LLM_PROVIDER", "openrouter")
    OPENAI_API_KEY:     str   = os.getenv("OPENAI_API_KEY", "")
    OPENROUTER_API_KEY: str   = os.getenv("OPENROUTER_API_KEY", "")
    OPENROUTER_BASE_URL: str  = "https://openrouter.ai/api/v1"
    OPENROUTER_MODEL:   str   = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o")

    # Agent temperature — fixed per agent to ensure determinism
    TEMP_QUALIFIER:     float = float(os.getenv("TEMP_QUALIFIER",  "0.2"))
    TEMP_ICP:           float = float(os.getenv("TEMP_ICP",        "0.3"))
    TEMP_OUTREACH:      float = float(os.getenv("TEMP_OUTREACH",   "0.7"))

    # ── Embedding ─────────────────────────────────────────────────────────────
    EMBEDDING_PROVIDER: str   = os.getenv("EMBEDDING_PROVIDER", "local")

    # ── LinkedIn ──────────────────────────────────────────────────────────────
    LINKEDIN_MCP_MODE:  str   = os.getenv("LINKEDIN_MCP_MODE",  "mock")
    LINKEDIN_MCP_URL:   str   = os.getenv("LINKEDIN_MCP_URL",   "http://localhost:3001")
    LINKEDIN_PROXY_URL: str   = os.getenv("LINKEDIN_PROXY_URL", "")
    LINKEDIN_TIMEOUT_S: float = float(os.getenv("LINKEDIN_TIMEOUT_S", "20"))
    LINKEDIN_MAX_RETRY: int   = int(os.getenv("LINKEDIN_MAX_RETRY",   "3"))

    # ── Company Intel ──────────────────────────────────────────────────────────
    CLEARBIT_API_KEY:   str   = os.getenv("CLEARBIT_API_KEY", "")
    CRUNCHBASE_API_KEY: str   = os.getenv("CRUNCHBASE_API_KEY", "")

    # ── Security / Auth ───────────────────────────────────────────────────────
    SECRET_KEY:         str   = os.getenv("SECRET_KEY", "supersecret-dev-key-change-in-prod")
    ALGORITHM:          str   = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))
    AUTH_MODE:          str   = os.getenv("AUTH_MODE", "dev")  # "dev" | "strict"

    # ── App ───────────────────────────────────────────────────────────────────
    APP_TITLE:          str   = "AI Lead Intelligence Platform"
    APP_VERSION:        str   = "2.0.0"
    CORS_ORIGINS:       list  = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://localhost:3000"
    ).split(",")

    # ── Pipeline Hardening ────────────────────────────────────────────────────
    # Per-agent timeouts in seconds (0 = no timeout)
    PIPELINE_TOTAL_TIMEOUT_S:  int = int(os.getenv("PIPELINE_TOTAL_TIMEOUT_S", "120"))
    LINKEDIN_AGENT_TIMEOUT_S:  int = int(os.getenv("LINKEDIN_AGENT_TIMEOUT_S",  "30"))
    OUTREACH_AGENT_TIMEOUT_S:  int = int(os.getenv("OUTREACH_AGENT_TIMEOUT_S",  "30"))
    # Min qualification score to proceed through pipeline
    QUALIFY_THRESHOLD:         float = float(os.getenv("QUALIFY_THRESHOLD", "0.35"))
    # Guardrail: Max output tokens from outreach agent (prevents runaway LLM)
    OUTREACH_MAX_TOKENS:       int   = int(os.getenv("OUTREACH_MAX_TOKENS", "800"))

    # ── Follow-up Automation ──────────────────────────────────────────────────
    FOLLOWUP_DAY_1:            int   = int(os.getenv("FOLLOWUP_DAY_1", "3"))
    FOLLOWUP_DAY_2:            int   = int(os.getenv("FOLLOWUP_DAY_2", "7"))
    MAX_FOLLOWUPS:             int   = int(os.getenv("MAX_FOLLOWUPS",  "2"))
    SCHEDULER_INTERVAL_SECONDS: int  = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "900"))

    # ── Observability ─────────────────────────────────────────────────────────
    LOG_LEVEL:  str = os.getenv("LOG_LEVEL", "INFO")
    SENTRY_DSN: str = os.getenv("SENTRY_DSN", "")

    # ── Future: Email / CRM ───────────────────────────────────────────────────
    SMTP_HOST:              str = os.getenv("SMTP_HOST", "")
    SMTP_PORT:              int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER:              str = os.getenv("SMTP_USER", "")
    SMTP_PASS:              str = os.getenv("SMTP_PASS", "")
    SENDGRID_API_KEY:       str = os.getenv("SENDGRID_API_KEY", "")
    HUBSPOT_API_KEY:        str = os.getenv("HUBSPOT_API_KEY", "")
    SALESFORCE_CLIENT_ID:   str = os.getenv("SALESFORCE_CLIENT_ID", "")
    SALESFORCE_CLIENT_SECRET: str = os.getenv("SALESFORCE_CLIENT_SECRET", "")


settings = Settings()
