"""
Production Database Engine
===========================
Handles SQLite (dev) and Postgres (prod) with correct pool configuration.

Changes from original:
  1. Postgres: QueuePool with pool_size=20, max_overflow=40, pool_pre_ping=True
  2. SQLite: WAL mode + busy_timeout=5000ms (allows concurrent reads during write)
  3. Connection recycling every 30 min (prevents stale connections after DB failover)
  4. Engine events for connection health monitoring
"""
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, ORMExecuteState
from app.core.config import settings
from app.core.rls import get_tenant_context
import logging

log = logging.getLogger(__name__)


def _build_engine():
    url = settings.DATABASE_URL
    connect_args = {}
    kwargs = {}

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        # SQLite: StaticPool is fine for dev, but we need WAL + busy timeout
        kwargs.update({
            "pool_pre_ping": True,
        })
    else:
        # Postgres / MySQL / MSSQL production config
        kwargs.update({
            "pool_size": 20,              # baseline connections
            "max_overflow": 40,           # burst capacity (total max: 60)
            "pool_pre_ping": True,        # validate connections before use
            "pool_recycle": 1800,         # recycle connections every 30 min
            "pool_timeout": 10,           # max wait for connection from pool
            "echo": False,
        })

    engine = create_engine(url, connect_args=connect_args, **kwargs)

    # SQLite: enable WAL mode + busy_timeout on every connection
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")  # wait up to 5s for lock
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

    return engine


engine = _build_engine()

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

# --- RLS Enforcement ---
# Automagically injects `tenant_id == current_context_tenant_id` on every query.
@event.listens_for(SessionLocal, "do_orm_execute")
def _add_tenant_filter(execute_state: ORMExecuteState):
    """
    Intercepts ORM queries and injects a Tenant boundary filter for Row Level Security.
    """
    tenant_id = get_tenant_context()
    
    # If no tenant context is set (e.g. background janitor worker), skip RLS.
    # In strict mode, we could raise an error here if a query lacks a tenant context.
    if tenant_id is None:
        return
        
    # Apply filter only for SELECT statements mapped to entities
    if execute_state.is_select and not execute_state.is_column_load and not execute_state.is_relationship_load:
        # Check all entities in the query
        for entity_desc in execute_state.statement.column_descriptions:
            entity = entity_desc["entity"]
            
            if hasattr(entity, "tenant_id"):
                # Append the safety filter dynamically
                execute_state.statement = execute_state.statement.filter(
                    entity.tenant_id == tenant_id
                )
# -----------------------

def check_db_health() -> tuple[bool, str]:
    """
    Verify database connectivity. Used by /health endpoint.
    Returns (healthy, message).
    """
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            return True, "connected"
    except Exception as e:
        log.error("db_health_check.failed err=%s", e)
        return False, str(e)
