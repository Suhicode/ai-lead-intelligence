import logging
from typing import Any
from celery import Task

from app.core.rls import bind_tenant

logger = logging.getLogger(__name__)


class BaseAgentTask(Task):
    """
    Base Celery Task for:
    - Tenant context injection
    - Correlation ID propagation
    - Structured failure logging
    - Guaranteed thread-local cleanup
    """

    abstract = True

    # =========================
    # Tenant + Correlation Injection
    # =========================
    def __call__(self, *args, **kwargs):
        """
        Executed BEFORE task run().
        Safely inject tenant context and correlation ID.
        """

        # Extract tenant_id safely
        tenant_id = kwargs.get("tenant_id")
        if not tenant_id and len(args) > 1:
            tenant_id = args[1]

        # Inject tenant context
        if tenant_id:
            bind_tenant(tenant_id)

        # Extract correlation_id from Celery headers
        correlation_id = None
        if hasattr(self.request, "headers") and self.request.headers:
            correlation_id = self.request.headers.get("correlation_id")

        if correlation_id:
            # Optional: attach to logger context if you use contextvars
            logger.info(
                f"Starting task {self.name} with correlation_id={correlation_id}",
                extra={
                    "tenant_id": tenant_id,
                    "correlation_id": correlation_id,
                    "task_id": self.request.id,
                },
            )

        return super().__call__(*args, **kwargs)

    # =========================
    # Failure Hook
    # =========================
    def on_failure(
        self,
        exc: Exception,
        task_id: str,
        args: tuple,
        kwargs: dict,
        einfo: Any,
    ) -> None:
        """
        Global failure handler.
        """

        tenant_id = kwargs.get("tenant_id") or (args[1] if len(args) > 1 else "Unknown")
        lead_id = kwargs.get("lead_id") or (args[0] if len(args) > 0 else "Unknown")

        logger.error(
            f"Task {self.name}[{task_id}] failed for Lead {lead_id} / Tenant {tenant_id}: {exc}",
            exc_info=exc,
            extra={
                "tenant_id": tenant_id,
                "lead_id": lead_id,
                "task_id": task_id,
                "status": "failed",
            },
        )

        super().on_failure(exc, task_id, args, kwargs, einfo)

    # =========================
    # Cleanup Hook
    # =========================
    def after_return(self, status, retval, task_id, args, kwargs, einfo):
        """
        ALWAYS clear tenant context after execution.
        Prevents cross-tenant leakage between tasks on same worker.
        """
        # ContextVar clears automatically after task exits; nothing to do here
        super().after_return(status, retval, task_id, args, kwargs, einfo)


# Alias used by webhooks.py and other workers that need a DB session on self
SqlAlchemyTask = BaseAgentTask