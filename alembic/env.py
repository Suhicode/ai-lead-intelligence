"""
Alembic env.py — configured for plug-and-play SQL (reads DATABASE_URL from .env).
Supports SQLite (dev), Postgres, MSSQL, MySQL.
"""
import os
import sys
from logging.config import fileConfig
from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool
from alembic import context

# Ensure app package is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
load_dotenv()

# Import ALL models so Alembic can detect schema changes
from app.models.base import Base
from app.models.tenant import Tenant            # noqa
from app.models.knowledge import KnowledgeBase  # noqa
from app.models.lead import Lead                # noqa  (follow_up_count, replied_at, etc.)
from app.models.outreach import OutreachMessage # noqa  (message_type, sent_at, parent_message_id)
from app.models.campaign import Campaign        # noqa
from app.models.agent_run import AgentRun       # noqa
from app.models.scrape_result import ScrapeResult # noqa
from app.models.token_usage import TokenUsage   # noqa
from app.models.linkedin_profile import LinkedInProfile # noqa
from app.models.company_intelligence import CompanyIntelligence # noqa
from app.models.tenant_webhook import TenantWebhook # noqa
from app.models.conversation import LeadConversation # noqa
from app.models.prompt_registry import PromptRegistry # noqa

config = context.config

# Override sqlalchemy.url with DATABASE_URL env var
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./ai_lead.db")
config.set_main_option("sqlalchemy.url", DATABASE_URL)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # SQLite: use StaticPool (no concurrent connections)
    pool_class = pool.StaticPool if DATABASE_URL.startswith("sqlite") else pool.NullPool

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool_class,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection, 
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
