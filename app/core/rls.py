from contextvars import ContextVar
from contextlib import contextmanager

# Context variable to hold the tenant ID for the current request/worker cycle
# Defaulting to None means NO tenant is currently active (used by background janitor jobs)
current_tenant_id: ContextVar[int | None] = ContextVar("current_tenant_id", default=None)

@contextmanager
def set_tenant_context(tenant_id: int | None):
    """
    Temporarily set the tenant context for the current execution flow (HTTP middleware).
    Use as a `with` block — automatically resets on exit.
    """
    token = current_tenant_id.set(tenant_id)
    try:
        yield
    finally:
        current_tenant_id.reset(token)

def bind_tenant(tenant_id: int | None) -> None:
    """
    Directly set the tenant context without a `with` block.
    Used by Celery tasks — the ContextVar resets automatically when the task thread exits.
    """
    current_tenant_id.set(tenant_id)

def get_tenant_context() -> int | None:
    """
    Retrieve the current active tenant ID from the context.
    """
    return current_tenant_id.get()
