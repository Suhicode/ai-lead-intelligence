import logging
import requests
import json
import hmac
import hashlib
from typing import Dict, Any

from app.workers.celery_app import celery_app
from app.workers.task_base import BaseAgentTask
from app.models.tenant_webhook import TenantWebhook
from app.core.database import SessionLocal

logger = logging.getLogger(__name__)

@celery_app.task(
    bind=True,
    base=BaseAgentTask,
    name="tenant.webhook.dispatch",
    max_retries=3,
    default_retry_delay=15
)
def dispatch_webhook(self, tenant_id: int, event_name: str, payload: Dict[str, Any]):
    """
    Finds matching webhooks for the tenant and event, signs the payload,
    and HTTP POSTs it to the tenant's registered endpoint.
    """
    db = SessionLocal()
    try:
        webhooks = db.query(TenantWebhook).filter(
            TenantWebhook.tenant_id == tenant_id,
            TenantWebhook.is_active == True
        ).all()

        for webhook in webhooks:
            if not webhook.events or event_name not in webhook.events:
                continue

            json_payload = json.dumps({
                "event": event_name,
                "data": payload
            })

            headers = {
                "Content-Type": "application/json",
                "X-AI-Lead-Event": event_name
            }

            # Sign payload if secret is configured
            if webhook.secret_key:
                signature = hmac.new(
                    webhook.secret_key.encode("utf-8"),
                    json_payload.encode("utf-8"),
                    hashlib.sha256
                ).hexdigest()
                headers["X-Hub-Signature-256"] = f"sha256={signature}"

            try:
                response = requests.post(
                    webhook.endpoint_url,
                    data=json_payload,
                    headers=headers,
                    timeout=5  # Strict 5s timeout
                )
                response.raise_for_status()
                logger.info(f"Webhook {event_name} dispatched to {webhook.endpoint_url}")
            except requests.exceptions.RequestException as e:
                logger.error(f"Webhook delivery failed for tenant {tenant_id}: {str(e)}")
                raise self.retry(exc=e)

    except Exception as e:
        logger.error(f"Error processing webhooks: {str(e)}")
        raise
    finally:
        db.close()
