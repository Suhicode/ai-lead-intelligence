from sqlalchemy import Column, Integer, String, DateTime, Float
from datetime import datetime
from .base import Base
from app.core.security import security

class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    plan = Column(String, default="free")
    balance = Column(Float, default=0.0)
    monthly_budget = Column(Float, default=10.0)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Encrypted Secrets
    _encrypted_openai_key = Column("openai_key", String, nullable=True)
    _encrypted_linkedin_cookie = Column("linkedin_cookie", String, nullable=True)
    
    @property
    def openai_key(self):
        return security.decrypt_secret(self._encrypted_openai_key)
        
    @openai_key.setter
    def openai_key(self, value):
        self._encrypted_openai_key = security.encrypt_secret(value)

    @property
    def linkedin_cookie(self):
        return security.decrypt_secret(self._encrypted_linkedin_cookie)
        
    @linkedin_cookie.setter
    def linkedin_cookie(self, value):
        self._encrypted_linkedin_cookie = security.encrypt_secret(value)
