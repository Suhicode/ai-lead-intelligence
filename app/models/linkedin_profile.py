"""
LinkedInProfile Model
======================
Stores decision makers found via LinkedIn MCP tool for a given lead.
One lead can have multiple decision makers ranked by seniority.

Decision Maker Roles (ranked highest to lowest priority):
  1. Founder / Co-Founder
  2. CEO / CTO / CPO
  3. VP Engineering / VP Product
  4. Head of Engineering / Head of Product
  5. Technical Manager / Engineering Manager
  6. Senior Engineer / Principal Engineer

The `dm_rank` column stores the resolved priority (1 = highest priority).
The `outreach_agent` picks the top-ranked profile to personalise the email.
"""
from sqlalchemy import Column, Integer, String, Text, Float, ForeignKey, DateTime, JSON, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime
from .base import Base


# Role → priority mapping used by the decision maker ranking logic
DM_ROLE_PRIORITY: dict[str, int] = {
    "founder":              1,
    "co-founder":           1,
    "ceo":                  2,
    "cto":                  2,
    "cpo":                  2,
    "chief technology":     2,
    "chief executive":      2,
    "chief product":        2,
    "vp engineering":       3,
    "vp product":           3,
    "vp of engineering":    3,   # handles 'VP of Engineering'
    "vp of product":        3,
    "vp of technology":     3,
    "vp of sales":          3,
    "vice president":       3,
    "head of engineering":  4,
    "head of product":      4,
    "head of technology":   4,
    "head of sales":        4,
    "technical manager":    5,
    "engineering manager":  5,
    "product manager":      5,
    "principal engineer":   6,
    "staff engineer":       6,
    "senior engineer":      7,
    "senior developer":     7,
}


def rank_role(title: str) -> int:
    """
    Return priority rank for a given job title (lower = higher priority).
    Normalises common patterns like 'VP of Engineering' → matches 'vp of engineering'.
    Defaults to 99 if title doesn't match any known DM pattern.
    """
    # Normalise: lowercase, collapse whitespace
    title_norm = " ".join(title.lower().split())
    for keyword, rank in DM_ROLE_PRIORITY.items():
        if keyword in title_norm:
            return rank
    return 99


class LinkedInProfile(Base):
    __tablename__ = "linkedin_profiles"

    id          = Column(Integer, primary_key=True, index=True)
    tenant_id   = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id     = Column(Integer, ForeignKey("leads.id"), nullable=False, index=True)

    # ── Profile identity ──────────────────────────────────────────────────────
    full_name       = Column(String(255), nullable=True)
    job_title       = Column(String(500), nullable=True)
    linkedin_url    = Column(String(500), nullable=True)
    profile_picture = Column(String(500), nullable=True)
    location        = Column(String(255), nullable=True)

    # ── Company context ───────────────────────────────────────────────────────
    company_name    = Column(String(255), nullable=True)
    years_at_company = Column(Float, nullable=True)   # e.g. 2.5 = 2.5 years

    # ── Decision maker ranking ───────────────────────────────────────────────
    # Computed by rank_role(job_title). 1 = Founder/CEO (highest priority)
    dm_rank         = Column(Integer, nullable=False, default=99, index=True)
    is_primary_dm   = Column(Boolean, nullable=False, default=False)

    # ── Engagement signals (from recent posts) ───────────────────────────────
    # Last 3-5 LinkedIn posts, stored as JSON list of {text, date, likes, comments}
    recent_posts    = Column(JSON, nullable=True, default=list)
    # Topics the prospect discusses frequently (extracted by NLP)
    post_topics     = Column(JSON, nullable=True, default=list)   # ["AI", "scaling", "DevOps"]
    # Engagement score (0-100) derived from post frequency and interactions
    engagement_score = Column(Float, nullable=True)

    # ── Raw MCP extraction ────────────────────────────────────────────────────
    raw_profile_data = Column(JSON, nullable=True)   # full MCP response dump

    # ── Lifecycle ─────────────────────────────────────────────────────────────
    extracted_at    = Column(DateTime, default=datetime.utcnow)
    updated_at      = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # ── Relationships ─────────────────────────────────────────────────────────
    tenant  = relationship("Tenant")
    lead    = relationship("Lead", back_populates="linkedin_profiles")

    def __repr__(self):
        return (
            f"<LinkedInProfile id={self.id} '{self.full_name}' "
            f"title='{self.job_title}' rank={self.dm_rank}>"
        )
