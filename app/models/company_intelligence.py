"""
CompanyIntelligence Model
==========================
Stores structured intelligence about a prospect's company.

One row per (tenant_id, lead_id) pair — upserted when re-researched.
Each row captures which data_source produced the intelligence so we
can mix sources (e.g. LinkedIn for headcount, Clearbit for funding).

Data Sources:
  linkedin    — LinkedIn MCP company page
  playwright  — Playwright scrape of company website
  clearbit    — Clearbit Enrichment API
  crunchbase  — Crunchbase API
  apollo      — Apollo.io API
  manual      — manually entered by the user
  combined    — merged from multiple sources

Indexing Strategy:
  ix_ci_tenant             tenant_id          — all tenant queries
  ix_ci_lead               lead_id            — lookup by lead
  ix_ci_tenant_industry    tenant_id, industry — ICP industry filtering
  ix_ci_tenant_size        tenant_id, employee_count_raw — size filtering
  ix_ci_funding            funding_stage       — investor-targeting filters
"""
from sqlalchemy import (
    Column, Integer, String, Text, Float,
    ForeignKey, DateTime, JSON, Index
)
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base


class CompanyIntelligence(Base):
    __tablename__ = "company_intelligence"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"),   nullable=False, unique=True)

    # ── Identity ──────────────────────────────────────────────────────────────
    company_name  = Column(String(255), nullable=True)
    website       = Column(String(500), nullable=True)
    linkedin_url  = Column(String(500), nullable=True)

    # ── Company Profile ───────────────────────────────────────────────────────
    industry      = Column(String(255), nullable=True, index=True)
    sub_industry  = Column(String(255), nullable=True)
    description   = Column(Text,        nullable=True)
    founded_year  = Column(Integer,     nullable=True)
    headquarters  = Column(String(255), nullable=True)

    # ── Size Signals ──────────────────────────────────────────────────────────
    # Raw string as returned by source ("201-500 employees") + numeric bucketed value
    employee_count_raw = Column(String(100), nullable=True)
    employee_count_min = Column(Integer,     nullable=True)   # parsed lower bound
    employee_count_max = Column(Integer,     nullable=True)   # parsed upper bound

    # ── Hiring Trends ─────────────────────────────────────────────────────────
    # JSON list: [{"role": "ML Engineer", "count": 5, "trend": "growing"}]
    open_roles    = Column(JSON, nullable=True, default=list)
    # "growing" | "stable" | "shrinking" | "unknown"
    hiring_trend  = Column(String(50), nullable=True)

    # ── Tech Stack ────────────────────────────────────────────────────────────
    # JSON list: ["Python", "React", "AWS", "Kubernetes"]
    tech_stack    = Column(JSON, nullable=True, default=list)

    # ── Funding ───────────────────────────────────────────────────────────────
    # "Pre-seed" | "Seed" | "Series A" | "Series B" | ... | "Public" | "Bootstrapped"
    funding_stage  = Column(String(100), nullable=True, index=True)
    # USD total funding raised (parsed from source)
    funding_amount = Column(Float,       nullable=True)
    last_raised_at = Column(DateTime,    nullable=True)
    investors      = Column(JSON,        nullable=True, default=list)  # ["a16z", "Y Combinator"]

    # ── News & Signals ────────────────────────────────────────────────────────
    # JSON list of recent news items: [{"headline": "...", "date": "...", "url": "..."}]
    recent_news    = Column(JSON, nullable=True, default=list)
    # Computed pain signals extracted from news/posts: ["expanding to APAC", "hiring AEs"]
    pain_signals   = Column(JSON, nullable=True, default=list)

    # ── Source Tracking ───────────────────────────────────────────────────────
    # Which tool produced this row (see module docstring for valid values)
    data_source    = Column(String(50),  nullable=False, default="unknown")
    # Confidence score 0.0–1.0 from the provider or computed heuristic
    confidence     = Column(Float,       nullable=True)
    # Raw JSON dump from the provider for future re-parsing
    raw_data       = Column(JSON,        nullable=True)

    # ── Lifecycle ─────────────────────────────────────────────────────────────
    researched_at  = Column(DateTime, default=datetime.utcnow)
    updated_at     = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # ── Relationships ─────────────────────────────────────────────────────────
    tenant = relationship("Tenant")
    lead   = relationship("Lead", back_populates="company_intelligence")

    __table_args__ = (
        Index("ix_ci_tenant_industry", "tenant_id", "industry"),
        Index("ix_ci_tenant_funding",  "tenant_id", "funding_stage"),
        Index("ix_ci_lead_unique",     "tenant_id", "lead_id"),
    )

    def to_dict(self) -> dict:
        news_joined = " ".join([n.get("headline", "") for n in (self.recent_news or [])]).lower()
        is_hiring = (self.hiring_trend in ["growing", "aggressively"]) or ("hiring" in news_joined)
        recently_funded = bool(self.funding_stage and self.funding_stage not in ["N/A", "Bootstrapped", "Unknown"])

        return {
            "company_name":     self.company_name,
            "industry":         self.industry,
            "employee_count":   self.employee_count_raw,
            "founded_year":     self.founded_year,
            "headquarters":     self.headquarters,
            "funding_stage":    self.funding_stage,
            "funding_amount":   self.funding_amount,
            "tech_stack":       self.tech_stack or [],
            "open_roles":       self.open_roles or [],
            "hiring_trend":     self.hiring_trend,
            "recent_news":      self.recent_news or [],
            "pain_signals":     self.pain_signals or [],
            "data_source":      self.data_source,
            "confidence":       self.confidence,
            "researched_at":    self.researched_at.isoformat() if self.researched_at else None,
            "is_hiring":        is_hiring,
            "recently_funded":  recently_funded,
        }

    def __repr__(self):
        return (
            f"<CompanyIntelligence lead={self.lead_id} "
            f"'{self.company_name}' src={self.data_source}>"
        )
