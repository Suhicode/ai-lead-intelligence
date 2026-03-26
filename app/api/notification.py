import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List
from uuid import UUID

from app.db.session import get_db
from app.models.notification import Notification
from app.schemas.notification import NotificationResponse, NotificationCreate

router = APIRouter(prefix="/notifications", tags=["Notifications"])
log = logging.getLogger(__name__)

@router.get("", response_model=List[NotificationResponse])
def get_notifications(
    tenant_id: int = Query(..., description="Tenant ID to filter notifications for"),
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """Fetch recent notifications for a tenant."""
    return db.query(Notification).filter(
        Notification.tenant_id == tenant_id
    ).order_by(Notification.created_at.desc()).limit(limit).all()

@router.patch("/{notification_id}/read", response_model=NotificationResponse)
def mark_notification_read(notification_id: UUID, db: Session = Depends(get_db)):
    """Mark a notification as read."""
    notification = db.query(Notification).filter(Notification.id == notification_id).first()
    if not notification:
        raise HTTPException(status_code=404, detail="Notification not found")
    
    notification.is_read = True
    db.commit()
    db.refresh(notification)
    return notification

@router.post("", response_model=NotificationResponse)
def create_notification(data: NotificationCreate, db: Session = Depends(get_db)):
    """Internal use: create a notification."""
    notif = Notification(
        tenant_id=data.tenant_id,
        type=data.type,
        title=data.title,
        message=data.message,
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)
    return notif
