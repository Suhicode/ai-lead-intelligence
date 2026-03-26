"""
Company Intelligence Service
=============================
Orchestrates multi-source company research.

Architecture:
  CompanyIntelService          ← public API, called by linkedin_agent_node
    └── CompanyResearchRouter   ← picks the best available provider
          ├── LinkedInProvider  ← LinkedIn MCP (mock or real)
          ├── PlaywrightProvider← scrape company website
          ├── ClearbitProvider  ← Clearbit API (optional)
          └── CrunchbaseProvider← Crunchbase (optional)

Provider Priority (waterfall — first success wins):
  1. LinkedIn (richest structured data, always available in mock mode)
  2. Playwright (public website, always available)
  3. Clearbit   (if CLEARBIT_API_KEY set)
  4. Crunchbase (if CRUNCHBASE_API_KEY set)

Results are merged into a single CompanyIntelligence row per lead.
Re-researching updates the existing row rather than creating duplicates.

Usage (inside linkedin_agent_node):
    from app.services.company.company_intel import CompanyIntelService
    svc = CompanyIntelService(db)
    intel = svc.research(lead, tenant_id)
    state["company_intel"] = intel.to_dict()
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Optional, Protocol, runtime_checkable

from sqlalchemy.orm import Session

from app.models.lead import Lead
from app.models.company_intelligence import CompanyIntelligence

log = logging.getLogger(__name__)


# ── Provider Protocol ─────────────────────────────────────────────────────────

@runtime_checkable
class CompanyDataProvider(Protocol):
    """Every provider must implement this interface."""

    @property
    def source_name(self) -> str: ...

    def is_available(self) -> bool: ...

    def research(
        self,
        company_name: str,
        website:      Optional[str],
        linkedin_url: Optional[str],
    ) -> Optional[dict]:
        """
        Return a dict matching CompanyIntelligence columns, or None on failure.
        The dict doesn't need to include every field — missing fields stay NULL.
        """
        ...


# ── Provider: LinkedIn (wraps existing linkedin_mcp) ─────────────────────────

class LinkedInProvider:
    source_name = "linkedin"

    def is_available(self) -> bool:
        return True   # always available — mock mode works without credentials

    def research(
        self,
        company_name: str,
        website:      Optional[str],
        linkedin_url: Optional[str],
    ) -> Optional[dict]:
        try:
            from app.services.linkedin.linkedin_mcp import linkedin_tool
            result = linkedin_tool.research_company(company_name, website)
            if not result.company_name and not result.industry:
                return None

            emp_min, emp_max = _parse_headcount(result.employee_count)
            return {
                "company_name":      result.company_name or company_name,
                "industry":          result.industry,
                "description":       result.description,
                "founded_year":      result.founding_year,
                "headquarters":      result.headquarters,
                "employee_count_raw": result.employee_count,
                "employee_count_min": emp_min,
                "employee_count_max": emp_max,
                "tech_stack":        result.tech_stack,
                "funding_stage":     result.funding_stage,
                "recent_news":       [{"headline": n, "date": None, "url": None}
                                      for n in (result.recent_news or [])],
                "data_source":       "linkedin",
                "confidence":        0.80,
                "raw_data":          result.raw,
            }
        except Exception as e:
            log.warning("company_intel.linkedin_fail company=%s err=%s", company_name, e)
            return None


class PlaywrightProvider:
    source_name = "playwright"

    def is_available(self) -> bool:
        try:
            import playwright  # noqa
            return True
        except ImportError:
            return False

    def research(
        self,
        company_name: str,
        website:      Optional[str],
        linkedin_url: Optional[str],
    ) -> Optional[dict]:
        """Scrape the company's public website for basic signals."""
        if not website:
            return None
        try:
            import asyncio
            from app.services.scraper.playwright_scraper import playwright_scraper

            loop = asyncio.new_event_loop()
            result = loop.run_until_complete(
                playwright_scraper.scrape(website, timeout_ms=15000)
            )
            loop.close()

            if not result.get("success"):
                return None

            text = result.get("extracted_text", "") or ""
            tech_hints = _extract_tech_hints(text)
            pain_signals = _extract_pain_signals(text)

            return {
                "company_name": result.get("title", company_name) or company_name,
                "description":  text[:500],
                "tech_stack":   tech_hints,
                "pain_signals": pain_signals,
                "website":      website,
                "data_source":  "playwright",
                "confidence":   0.50,
                "raw_data":     {"url": website, "title": result.get("title")},
            }
        except Exception as e:
            log.warning("company_intel.playwright_fail url=%s err=%s", website, e)
            return None


class ClearbitProvider:
    source_name = "clearbit"

    def is_available(self) -> bool:
        import os
        return bool(os.getenv("CLEARBIT_API_KEY"))

    def research(
        self,
        company_name: str,
        website:      Optional[str],
        linkedin_url: Optional[str],
    ) -> Optional[dict]:
        import os, httpx
        key = os.getenv("CLEARBIT_API_KEY", "")
        if not key or not website:
            return None
        try:
            domain = website.replace("https://", "").replace("http://", "").split("/")[0]
            resp = httpx.get(
                f"https://company.clearbit.com/v2/companies/find?domain={domain}",
                headers={"Authorization": f"Bearer {key}"},
                timeout=10.0,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            emp = data.get("metrics", {}).get("employees")
            emp_min, emp_max = (emp, emp) if emp else (None, None)
            return {
                "company_name":      data.get("name", company_name),
                "industry":          data.get("category", {}).get("industry"),
                "description":       data.get("description"),
                "founded_year":      data.get("foundedYear"),
                "headquarters":      data.get("location"),
                "employee_count_raw": str(emp) if emp else None,
                "employee_count_min": emp_min,
                "employee_count_max": emp_max,
                "tech_stack":        [t["name"] for t in data.get("tech", [])],
                "funding_stage":     data.get("metrics", {}).get("raised"),
                "data_source":       "clearbit",
                "confidence":        0.90,
                "raw_data":          data,
            }
        except Exception as e:
            log.warning("company_intel.clearbit_fail company=%s err=%s", company_name, e)
            return None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_headcount(raw: Optional[str]) -> tuple[Optional[int], Optional[int]]:
    """Parse '201-500 employees' → (201, 500)."""
    if not raw:
        return None, None
    nums = re.findall(r'\d+', raw.replace(",", ""))
    if len(nums) == 2:
        return int(nums[0]), int(nums[1])
    if len(nums) == 1:
        v = int(nums[0])
        return v, v
    return None, None


_TECH_KEYWORDS = [
    "Python", "JavaScript", "TypeScript", "React", "Vue", "Angular",
    "Node.js", "FastAPI", "Django", "Flask", "Go", "Rust", "Java",
    "Kubernetes", "Docker", "AWS", "GCP", "Azure", "Terraform",
    "PostgreSQL", "MySQL", "MongoDB", "Redis", "Kafka", "Elasticsearch",
    "Snowflake", "dbt", "Airflow", "Spark", "TensorFlow", "PyTorch",
    "OpenAI", "LangChain", "Pinecone", "Salesforce", "HubSpot",
]

def _extract_tech_hints(text: str) -> list[str]:
    found = []
    text_lower = text.lower()
    for tech in _TECH_KEYWORDS:
        if tech.lower() in text_lower:
            found.append(tech)
    return found[:15]


_PAIN_PATTERNS = [
    (r"(scaling|scale)\s+(challenge|problem|issue)", "scaling challenges"),
    (r"(manual|time-consuming)\s+process",           "manual processes"),
    (r"(hiring|recruiting)\s+(fast|rapidly|aggressively)", "rapid hiring"),
    (r"(expanding|expansion)\s+to\s+\w+",            "geographic expansion"),
    (r"(raise|raised|funding|series [a-e])",          "recently funded"),
    (r"(automat|AI|machine learning)",                "automation interest"),
]

def _extract_pain_signals(text: str) -> list[str]:
    signals = []
    text_lower = text.lower()
    for pattern, label in _PAIN_PATTERNS:
        if re.search(pattern, text_lower):
            signals.append(label)
    return signals


# ── Core Service ──────────────────────────────────────────────────────────────

class CompanyIntelService:
    """
    Orchestrates company research across multiple providers.

    Usage:
        svc   = CompanyIntelService(db)
        intel = svc.research(lead, tenant_id=1)
        state["company_intel"] = intel.to_dict()
    """

    def __init__(self, db: Session):
        self.db = db
        self._providers: list[CompanyDataProvider] = [
            LinkedInProvider(),
            ClearbitProvider(),
            PlaywrightProvider(),
        ]

    def research(
        self,
        lead:         Lead,
        tenant_id:    int,
        force_refresh: bool = False,
    ) -> CompanyIntelligence:
        """
        Research a company using the best available provider.

        Algorithm:
          1. Check DB for existing recent intelligence (< 7 days old)
          2. If fresh exists and not force_refresh → return it
          3. Try each provider in priority order until one succeeds
          4. Upsert (create or update) the CompanyIntelligence row
          5. Return the ORM object

        Returns existing record unchanged if all providers fail.
        """
        # Check for existing fresh intelligence
        existing = self.db.query(CompanyIntelligence).filter(
            CompanyIntelligence.lead_id   == lead.id,
            CompanyIntelligence.tenant_id == tenant_id,
        ).first()

        if existing and not force_refresh:
            age_hours = (datetime.utcnow() - existing.researched_at).total_seconds() / 3600
            if age_hours < 168:  # 7 days
                log.info(
                    "company_intel.cache_hit lead_id=%d age_h=%.1f",
                    lead.id, age_hours
                )
                return existing

        # Try providers waterfall
        raw_data: Optional[dict] = None
        used_source = "unknown"

        for provider in self._providers:
            if not provider.is_available():
                continue
            try:
                raw_data = provider.research(
                    company_name = lead.company_name,
                    website      = lead.website,
                    linkedin_url = lead.linkedin_url,
                )
                if raw_data:
                    used_source = provider.source_name
                    log.info(
                        "company_intel.research_ok lead_id=%d source=%s confidence=%.2f",
                        lead.id, used_source, raw_data.get("confidence", 0)
                    )
                    break
            except Exception as e:
                log.warning(
                    "company_intel.provider_fail source=%s lead_id=%d err=%s",
                    provider.source_name, lead.id, e
                )

        if not raw_data:
            log.warning("company_intel.all_providers_failed lead_id=%d", lead.id)
            raw_data = {
                "company_name": lead.company_name,
                "data_source":  "unknown",
                "confidence":   0.0,
            }

        # Upsert: create or update
        if existing:
            for key, value in raw_data.items():
                if hasattr(existing, key) and value is not None:
                    setattr(existing, key, value)
            existing.updated_at = datetime.utcnow()
            self.db.commit()
            log.info("company_intel.updated lead_id=%d", lead.id)
            return existing
        else:
            intel = CompanyIntelligence(
                tenant_id  = tenant_id,
                lead_id    = lead.id,
                website    = lead.website,
                linkedin_url = lead.linkedin_url,
                **{k: v for k, v in raw_data.items()
                   if hasattr(CompanyIntelligence, k)},
            )
            self.db.add(intel)
            self.db.commit()
            self.db.refresh(intel)
            log.info("company_intel.created lead_id=%d source=%s", lead.id, used_source)
            return intel
