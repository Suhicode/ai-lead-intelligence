"""
Lead Scraper Service — wraps PlaywrightScraper and persists results to DB.
"""
import asyncio
from sqlalchemy.orm import Session
from app.models.lead import Lead
from app.models.scrape_result import ScrapeResult
from app.services.scraper.playwright_scraper import playwright_scraper
import httpx
import re
import logging

log = logging.getLogger(__name__)


class LeadScraperService:

    def __init__(self, db: Session):
        self.db = db

    async def scrape_lead_website(self, lead: Lead) -> ScrapeResult:
        """
        Scrape the lead's website using Playwright, persist result, and
        update lead.scraped_content for use by AI agents.
        """
        if not lead.website:
            raise ValueError(f"Lead {lead.id} has no website URL")

        url = lead.website
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        # 1. Fast Static Fetch Mode (Bypasses Playwright overhead)
        scrape_data = await self._fast_static_scrape(url)

        # 2. JS-Render Mode Fallback (Playwright)
        # If static fails, times out, or returns very little text (JS-heavy SPA)
        if not scrape_data["success"] or len(scrape_data.get("extracted_text", "")) < 500:
            log.info(f"Static scrape insufficient for {url}, falling back to Playwright...")
            pw_data = await playwright_scraper.scrape(url)
            
            # Use Playwright data if it succeeded OR if we had no static data at all
            if pw_data["success"] or not scrape_data["success"]:
                scrape_data = pw_data

        # Persist to DB
        result = ScrapeResult(
            lead_id=lead.id,
            url=lead.website,
            page_title=scrape_data.get("title", ""),
            meta_description=scrape_data.get("meta_description", ""),
            raw_html=scrape_data.get("raw_html", ""),
            extracted_text=scrape_data.get("extracted_text", ""),
            status="success" if scrape_data["success"] else "failed",
            error_message=scrape_data.get("error")
        )
        self.db.add(result)

        if scrape_data["success"] and scrape_data.get("extracted_text"):
            lead.scraped_content = scrape_data["extracted_text"]

        self.db.commit()
        self.db.refresh(result)

        return result

    async def _fast_static_scrape(self, url: str) -> dict:
        """Attempts a fast HTTP GET request without a headless browser."""
        result = {
            "url": url, "title": "", "meta_description": "",
            "raw_html": "", "extracted_text": "",
            "success": False, "error": None
        }
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
                resp = await client.get(url, headers=headers, follow_redirects=True)
                resp.raise_for_status()
                html = resp.text
                result["raw_html"] = html
                
                # Extract Title
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
                if title_match:
                    result["title"] = title_match.group(1).strip()
                    
                # Robust Static Text Extraction
                extracted = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.IGNORECASE | re.DOTALL)
                extracted = re.sub(r"<style[^>]*>.*?</style>", " ", extracted, flags=re.IGNORECASE | re.DOTALL)
                extracted = re.sub(r"<[^>]+>", " ", extracted)
                extracted = re.sub(r"&[a-zA-Z]+;", " ", extracted)
                
                clean = re.sub(r'\n{3,}', '\n\n', extracted)
                clean = re.sub(r'[ \t]{2,}', ' ', clean)
                result["extracted_text"] = clean[:8000].strip()
                result["success"] = True
        except Exception as e:
            result["error"] = f"Static fetch failed: {e}"
            
        return result
