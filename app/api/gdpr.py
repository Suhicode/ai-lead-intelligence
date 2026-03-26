from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.services.gdpr_service import GDPRService
from app.core.rls import get_tenant_context

router = APIRouter(prefix="/gdpr", tags=["GDPR/Compliance"])

@router.delete("/forget/{email}")
def right_to_be_forgotten(email: str, db: Session = Depends(get_db)):
    """
    Enterprise Compliance Endpoint.
    Completely purges all data related to a lead's email across the active tenant boundary.
    """
    tenant_id = get_tenant_context()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Tenant context missing for GDPR deletion")
        
    result = GDPRService.forget_lead_by_email(db, tenant_id, email)
    return result
