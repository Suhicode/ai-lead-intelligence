from sqlalchemy import Column, Integer, String, Text, ForeignKey, Float, DateTime, JSON
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base

class Lead(Base):
    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), nullable=True, index=True)

    company_name = Column(String(255), nullable=False)
    website = Column(String(500), nullable=True)
    contact_email = Column(String(255), nullable=True)
    linkedin_url = Column(String(500), nullable=True)
    industry = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    pain_points = Column(Text, nullable=True)
    scraped_content = Column(Text, nullable=True)

    # Embedding stored as JSON (compatible with all SQL backends)
    embedding = Column(JSON, nullable=True)

    # AI Scores
    similarity_score = Column(Float, nullable=True)
    qualification_score = Column(Float, nullable=True)
    qualification_reason = Column(Text, nullable=True)
    semantic_relevance_score = Column(Float, nullable=True)

    # Lifecycle
    status = Column(String(50), default="new")  # new, processing, qualified, disqualified
    outreach_status = Column(String(50), default="pending")  # pending, drafted, sent

    created_at = Column(DateTime, default=datetime.utcnow)

    # ── Follow-up automation columns ─────────────────────────────────────────
    # Number of follow-up emails already sent (0 = only initial, 1 = FU#1 sent, 2 = FU#2 sent)
    follow_up_count = Column(Integer, default=0, nullable=False)
    # Set by the /mark-sent endpoint or outreach dispatch; drives FU scheduling
    last_outreach_sent_at = Column(DateTime, nullable=True)
    # Set by /mark-replied; stops all future follow-ups immediately
    replied_at = Column(DateTime, nullable=True)
    # Precomputed by scheduler: absolute UTC datetime when the next FU is due
    # NULL = no follow-up scheduled (either not sent, replied, or max FUs reached)
    next_followup_at = Column(DateTime, nullable=True, index=True)

    tenant = relationship("Tenant")
    outreach_messages  = relationship("OutreachMessage",     back_populates="lead", cascade="all, delete-orphan")
    scrape_results     = relationship("ScrapeResult",        back_populates="lead", cascade="all, delete-orphan")
    agent_runs         = relationship("AgentRun",            back_populates="lead", cascade="all, delete-orphan")
    linkedin_profiles  = relationship("LinkedInProfile",     back_populates="lead", cascade="all, delete-orphan")
    company_intelligence = relationship("CompanyIntelligence", back_populates="lead",
                                        cascade="all, delete-orphan", uselist=False)
