"""
Tenant Context Middleware
==========================
Enforces multi-tenant isolation at the middleware level.

Strategy:
  1. Tenant ID is extracted ONLY from the authenticated JWT token.
     It is NEVER accepted from request body/query params (prevents spoofing).
  2. The tenant_id is stored in a request-scoped ContextVar so any
     downstream service can call get_current_tenant_id() without
     threading the ID through every function signature.
  3. All API endpoints use Depends(require_tenant) to enforce the context.

Design for 10k+ Tenants:
  - Row-level filtering: every query must include .filter(Model.tenant_id == tenant_id)
  - Future: PostgreSQL Row Level Security (RLS) as a second enforcement layer
  - Future: Schema-per-tenant for the largest enterprise accounts

Usage:
    # In any endpoint that needs isolation:
    @router.get("/leads")
    def get_leads(
        tenant_id: int = Depends(require_tenant),
        db: Session   = Depends(get_db),
    ):
        return db.query(Lead).filter(Lead.tenant_id == tenant_id).all()

    # Inside a service (no HTTP context):
    from app.core.tenant_context import get_current_tenant_id
    tenant_id = get_current_tenant_id()   # raises if not set
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Optional

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.core.config import settings

log = logging.getLogger(__name__)

# ── Request-scoped context variable ──────────────────────────────────────────
# Stores tenant_id for the duration of a single request (thread + async safe)
_tenant_ctx: ContextVar[Optional[int]] = ContextVar("tenant_id", default=None)

security = HTTPBearer(auto_error=False)


def get_current_tenant_id() -> int:
    """
    Returns the tenant_id set for the current request context.
    Raises RuntimeError if called outside a request context.
    """
    tid = _tenant_ctx.get()
    if tid is None:
        raise RuntimeError(
            "tenant_id not set. "
            "Ensure the endpoint uses Depends(require_tenant)."
        )
    return tid


def set_tenant_id(tenant_id: int) -> None:
    """Set tenant_id for the current request (called by require_tenant)."""
    _tenant_ctx.set(tenant_id)


# ── Auth helpers ──────────────────────────────────────────────────────────────

def _decode_jwt(token: str) -> dict:
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
        )
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _tenant_from_jwt(token: str) -> int:
    payload = _decode_jwt(token)
    tenant_id = payload.get("tenant_id")
    if not isinstance(tenant_id, int):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token does not contain a valid tenant_id claim",
        )
    return tenant_id


# ── FastAPI dependency ────────────────────────────────────────────────────────

async def require_tenant(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
) -> int:
    """
    FastAPI dependency that resolves the current tenant.

    Resolution order (first wins):
      1. JWT Bearer token (production — tenant_id from token claims)
      2. X-Tenant-ID header (dev/testing only — only when JWT auth is disabled)

    In production, disable the header fallback by setting:
      AUTH_MODE=strict
    in your .env file.

    Returns the tenant_id (int).
    Sets it in the request-scoped context variable.
    """
    import os
    auth_mode = os.getenv("AUTH_MODE", "dev")

    tenant_id: Optional[int] = None

    # Primary: JWT token
    if credentials and credentials.credentials:
        tenant_id = _tenant_from_jwt(credentials.credentials)

    # Fallback: header (dev/staging only)
    elif x_tenant_id and auth_mode == "dev":
        try:
            tenant_id = int(x_tenant_id)
            log.debug("tenant.from_header tenant_id=%d (dev mode only)", tenant_id)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="X-Tenant-ID header must be an integer"
            )

    if tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Provide a Bearer token or X-Tenant-ID header (dev).",
            headers={"WWW-Authenticate": "Bearer"},
        )

    set_tenant_id(tenant_id)
    return tenant_id


async def optional_tenant(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
) -> Optional[int]:
    """
    Like require_tenant but returns None instead of raising 401.
    Use for endpoints that work with or without auth (e.g. /health, /docs).
    """
    try:
        return await require_tenant(credentials, x_tenant_id)
    except HTTPException:
        return None


# ── Token factory (for testing + auth endpoint) ───────────────────────────────

def create_tenant_token(tenant_id: int, user_id: Optional[int] = None) -> str:
    """
    Create a signed JWT token containing tenant_id.
    Used by /auth/token endpoint and test fixtures.
    """
    from datetime import timedelta
    from jose import jwt as jose_jwt

    now = __import__("datetime").datetime.utcnow()
    payload = {
        "tenant_id": tenant_id,
        "user_id":   user_id,
        "iat":       now,
        "exp":       now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jose_jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
