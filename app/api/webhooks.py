from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List
import uuid

from app.db.session import get_db
from app.models.tenant_webhook import TenantWebhook
from app.schemas.tenant import WebhookCreate, WebhookResponse
from app.core.rls import get_tenant_context

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

@router.post("", response_model=WebhookResponse, status_code=status.HTTP_201_CREATED)
def create_webhook(webhook: WebhookCreate, db: Session = Depends(get_db)):
    """Register a new webhook for the current tenant."""
    tenant_id = get_tenant_context()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Tenant context missing")

    new_webhook = TenantWebhook(
        tenant_id=tenant_id,
        endpoint_url=webhook.endpoint_url,
        events=webhook.events,
        secret_key=str(uuid.uuid4()),
        is_active=True
    )
    db.add(new_webhook)
    db.commit()
    db.refresh(new_webhook)
    return new_webhook

@router.get("", response_model=List[WebhookResponse])
def list_webhooks(db: Session = Depends(get_db)):
    """List all registered webhooks for the tenant."""
    tenant_id = get_tenant_context()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Tenant context missing")
    return db.query(TenantWebhook).filter(TenantWebhook.tenant_id == tenant_id).all()

@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_webhook(webhook_id: int, db: Session = Depends(get_db)):
    """Delete a webhook by ID."""
    tenant_id = get_tenant_context()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Tenant context missing")

    webhook = db.query(TenantWebhook).filter(
        TenantWebhook.id == webhook_id,
        TenantWebhook.tenant_id == tenant_id
    ).first()
    if not webhook:
        raise HTTPException(status_code=404, detail="Webhook not found")
    db.delete(webhook)
    db.commit()
    return None
